"""AcpExecutor: drive *any* agent that speaks the Agent Client Protocol (ACP).

ACP (agentclientprotocol.com) is an open, editor-agnostic protocol: a JSON-RPC
2.0 conversation over newline-delimited JSON on a subprocess's stdin/stdout. Its
whole premise is that the *client* need not know which agent it drives — Goose
(``goose acp``), Qwen Code (``qwen --acp``), Gemini CLI
(``gemini --experimental-acp``), Zed's Claude Code bridge
(``@zed-industries/claude-code-acp``) and any in-house agent all speak the same
wire.

This executor is the **generic** counterpart to the vendor-specific
:class:`~omnigent.inner.goose_executor.GooseExecutor` /
:class:`~omnigent.inner.qwen_executor.QwenExecutor`: it spawns whatever command a
user configured (:class:`AcpAgentConfig.command`) and speaks ACP against it. The
handful of things those two hardcode become config knobs here:

* ``command``            — the argv to launch (``shlex``-split; never a shell).
* ``session_id_mode``    — ``"server"`` (agent assigns the id, Goose-style) or
                           ``"client"`` (we generate it, Qwen-style).
* ``send_model_in_session_new`` / ``model`` — send a non-standard ``model`` field
                           in ``session/new`` (Qwen accepts it; most agents take
                           the model from their own config / the command's flags).

Protocol flow (identical for every ACP agent):
  1. ``initialize``     — handshake; learn ``agentCapabilities`` (image support).
  2. ``session/new``    — create/adopt a session id + ``cwd`` + ``mcpServers``.
  3. ``session/prompt`` — send a user turn; consume streaming ``session/update``
     notifications (``agent_message_chunk``, ``agent_thought_chunk``,
     ``tool_call`` / ``tool_call_update``), answer any server-initiated
     ``session/request_permission`` / ``fs/*`` requests, then read the final
     response (``stopReason`` + optional ``usage``).
  4. Re-use the same session id for later turns (the agent retains context).

The agent runs its own agent loop, tool execution, context window and compaction
internally. This executor translates the ACP event stream into Omnigent
:class:`ExecutorEvent`s and routes the agent's permission requests through
Omnigent's TOOL_CALL policy + human-consent elicitation.

Vs. the Goose executor this generalizes, it additionally: renders the agent's
tool calls as Omnigent tool cards (``tool_call`` → ``ToolCallRequest``,
``tool_call_update`` → ``ToolCallComplete``), forwards reasoning
(``agent_thought_chunk`` → ``ReasoningChunk``), and honors interrupts via the ACP
``session/cancel`` notification.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import secrets
import shlex
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeAlias
from urllib.parse import quote, unquote, urlparse

from omnigent.debug_logging import debug_event
from omnigent.inner import _proc
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.acp_extension import NO_ACP_EXTENSION, AcpExtension, AcpPermissionStance
from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentStart, read_subagent_events
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ModelOptionsReported,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    describe_exception,
)
from omnigent.inner.os_env import OSEnvironment, create_os_environment
from omnigent.memory_availability import MEMORY_READ_TOOL_NAMES
from omnigent.native.native_policy_hook import decode_json_object_arguments
from omnigent.native.unprompted_tools import UNPROMPTED_OMNIGENT_TOOLS
from omnigent.policies.builtins._shell import SHELL_TOOLS
from omnigent.policies.builtins.safety import NATIVE_WRITE_TOOLS, apply_patch_targets
from omnigent.process_logging import current_process_log_path, display_log_path

from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
    validate_harness_sandbox,
)

logger = logging.getLogger(__name__)

ACP_CANCEL_GRACE_SECONDS = 1.0
_ACP_TERMINATION_TIMEOUT_SECONDS = 5.0
_ACP_CLEANUP_HEADROOM_SECONDS = 1.0
ACP_REAP_TIMEOUT_SECONDS = (
    ACP_CANCEL_GRACE_SECONDS + _ACP_TERMINATION_TIMEOUT_SECONDS + _ACP_CLEANUP_HEADROOM_SECONDS
)

# ACP's JSON-RPC schema is agent-owned and extensible; consumers narrow fields
# before use.
_AcpJsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


class _PolicyVerdict(Protocol):
    action: str


_PolicyEvaluator: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_PolicyVerdict]]
_ElicitationHandler: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[bool]]
# Choice-aware elicitation: offers the agent's own permission options and returns
# the chosen label (``None`` = declined). Optional; falls back to the yes/no form.
_ElicitationChoiceHandler: TypeAlias = Callable[
    [str, _AcpJsonObject, Sequence[str]], Awaitable[str | None]
]
_ToolExecutor: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_AcpJsonObject]]

# ACP error code an agent maps to a filesystem "not found" (ENOENT) when a
# delegated ``fs/read_text_file`` misses — the reference ACP client lib special-
# cases exactly this code. Any other code surfaces raw.
_ACP_RESOURCE_NOT_FOUND_CODE = -32002

# ACP protocol constants (JSON-RPC 2.0 method names).
_AGENT_METHOD_INITIALIZE = "initialize"
_AGENT_METHOD_AUTHENTICATE = "authenticate"
_AGENT_METHOD_SESSION_NEW = "session/new"
_AGENT_METHOD_SESSION_PROMPT = "session/prompt"
# ACP ``session/set_mode`` selects one of the session modes ``session/new`` advertised.
_AGENT_METHOD_SET_MODE = "session/set_mode"
# Browser/device-login method ids that cannot complete on a headless sandbox.
_ACP_INTERACTIVE_AUTH_METHODS = frozenset({"grok.com"})
# ACP error code an agent returns when a request requires ``authenticate``
# first (Grok Build's ``session/new`` uses it for "Authentication required").
_ACP_AUTH_REQUIRED_CODE = -32000

# Notification sent *from* the agent to the client (streaming progress).
_CLIENT_NOTIFICATION_SESSION_UPDATE = "session/update"
# Notification sent *from* the client to the agent to abort the current turn.
_CLIENT_NOTIFICATION_SESSION_CANCEL = "session/cancel"

# ACP tool-call kinds a permission request can carry. Reads are answered without a card
# under a permission stance; ``edit`` only under one that auto-accepts edits.
_READ_TOOL_KINDS = frozenset({"read", "search", "think"})
_EDIT_TOOL_KIND = "edit"
# agy's generic MCP tool, whose input names the server and tool it routes to.
_GENERIC_MCP_TOOL = "call_mcp_tool"
# Omnigent tools a stance answers without a card: read-only ones, plus the journal, timer and
# reminder tools native sessions also run unprompted. The rest ask unless bypassPermissions.
_STANCE_ALLOWED_OMNIGENT_TOOLS = frozenset(
    {
        "list_comments",
        "load_skill",
        "read_skill_file",
        "sys_agent_get",
        "sys_agent_list",
        "sys_journal_read",
        "sys_list_models",
        "sys_read_inbox",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_list",
        "sys_terminal_list",
        "sys_terminal_read",
        *MEMORY_READ_TOOL_NAMES,
        *UNPROMPTED_OMNIGENT_TOOLS,
    }
)

# Server-initiated request methods (agent → client).
_AGENT_REQUEST_REQUEST_PERMISSION = "session/request_permission"

# session/update.update.sessionUpdate discriminator values we map.
_UPDATE_AGENT_MESSAGE_CHUNK = "agent_message_chunk"
_UPDATE_AGENT_THOUGHT_CHUNK = "agent_thought_chunk"
_UPDATE_TOOL_CALL = "tool_call"
_UPDATE_TOOL_CALL_UPDATE = "tool_call_update"
_UPDATE_USAGE = "usage_update"
_UPDATE_CONFIG_OPTION = "config_option_update"

# ACP ``session/set_config_option`` — the standard warm-switch method. The
# option id for the model, and the param name the agent expects (``configId``,
# not ``optionId``).
_AGENT_METHOD_SET_CONFIG_OPTION = "session/set_config_option"
_CONFIG_OPTION_MODEL = "model"

# ACP ``session/set_model`` — the model-selection API an agent advertises by
# returning a ``models`` object from ``session/new`` (``availableModels`` plus
# ``currentModelId``) instead of exposing a ``model`` config option. Cline speaks
# this shape and never sends ``config_option_update``, so an agent selected this
# way is unreachable through ``session/set_config_option`` alone.
_AGENT_METHOD_SET_MODEL = "session/set_model"

# ACP tool-call lifecycle statuses (the terminal ones close a tool card).
_TOOL_STATUS_COMPLETED = "completed"
_TOOL_STATUS_FAILED = "failed"

# Policy identity comes from protocol fields, not the display title.
# Moves and deletes use write policies.
_ACP_KIND_TOOL_NAMES: dict[str, str] = {
    "execute": "sys_os_shell",  # runs a command
    "edit": "sys_os_edit",  # mutates a file
    "read": "sys_os_read",  # reads a file / data source
    "move": "sys_os_edit",  # renames / moves a file
    "delete": "sys_os_edit",  # removes a file
}
# Canonical tools require their command or filesystem target.
_CANONICAL_TOOL_REQUIRED_ARGS: dict[str, str] = {
    "sys_os_shell": "command",
    "sys_os_edit": "path",
    "sys_os_read": "path",
}
# Path-like argument keys a native-harness rawInput may carry the target under.
_PATH_LIKE_ARG_KEYS: tuple[str, ...] = ("path", "file_path", "notebook_path", "absolute_path")

# Only recognized metadata names identify a tool; rawInput is never an identity.
# Keep this mapping aligned with the shell and write policy families.
_NATIVE_TOOL_CANONICAL: dict[str, str] = {
    **dict.fromkeys(SHELL_TOOLS, "sys_os_shell"),
    **dict.fromkeys(NATIVE_WRITE_TOOLS, "sys_os_edit"),
    "write": "sys_os_edit",
    "edit": "sys_os_edit",
    "write_file": "sys_os_edit",
    "developer__write": "sys_os_edit",
    "developer__edit": "sys_os_edit",
    "developer__text_editor": "sys_os_edit",
    "developer__read_image": "sys_os_read",
    "read": "sys_os_read",
    "Read": "sys_os_read",
    "read_file": "sys_os_read",
}
# Search / listing tools keep their own policy-recognized names instead of the
# single-file read contract: their inputs are pattern / query shaped, and an
# OS-tool approval policy gates them by name. Keep in sync with the search /
# listing families in ``policies/builtins/safety.py``.
_NATIVE_SEARCH_TOOL_NAMES: frozenset[str] = frozenset(
    {"Grep", "Glob", "grep", "glob", "search_files", "developer__tree"}
)
# Move endpoints: the keys an ACP move carries its source and destination under
# beside the ordinary path-like keys.
_MOVE_SOURCE_KEYS: tuple[str, ...] = (*_PATH_LIKE_ARG_KEYS, "source")
_MOVE_DESTINATION_KEYS: tuple[str, ...] = ("destination", "new_path")
# File markers of the apply-patch diff dialect some agents send as edit content.
_APPLY_PATCH_FILE_MARKERS: tuple[str, ...] = (
    "*** Update File: ",
    "*** Add File: ",
    "*** Delete File: ",
    "*** Move to: ",
)


def _machine_tool_candidates(tool_call: _AcpJsonObject) -> list[str]:
    """Extract machine names supplied in harness metadata, never raw arguments."""
    meta = tool_call.get("_meta")
    goose = meta.get("goose") if isinstance(meta, dict) else None
    candidates: list[str] = []
    if isinstance(goose, dict):
        inner = goose.get("toolCall")
        meta_tool = (inner.get("toolName") if isinstance(inner, dict) else None) or goose.get(
            "toolName"
        )
        if isinstance(meta_tool, str) and meta_tool:
            candidates.append(meta_tool)
    return candidates


def _patch_text_file_targets(text: str) -> list[str] | None:
    """Collect the targets of a diff or apply-patch text, or None when unreadable.

    Two readers run over the text: the unified reader for ``---`` / ``+++`` and git
    headers, and the shared apply-patch reader for ``*** `` file headers, which
    also reads indented headers.
    """
    parsed = _diff_file_targets(text)
    if parsed is None:
        return None
    return [*parsed, *apply_patch_targets(text)]


def _diff_file_targets(diff: str) -> list[str] | None:
    """Collect diff targets outside hunk bodies, or return None when ambiguous."""
    targets: list[str] = []
    old_left = new_left = 0
    in_hunk = False
    unbounded_hunk = False
    apply_patch_dialect = False
    git_headers = False
    # Split on "\n" only, as the applier does: str.splitlines() also breaks on
    # Unicode separators, so a path is read whole.
    for line in diff.split("\n"):
        if in_hunk:
            if unbounded_hunk:
                if line.startswith("*** "):
                    in_hunk = False
                    unbounded_hunk = False
                else:
                    continue
            elif old_left <= 0 and new_left <= 0:
                in_hunk = False
            elif line.startswith("-"):
                old_left -= 1
                if old_left < 0:
                    return None
            elif line.startswith("+"):
                new_left -= 1
                if new_left < 0:
                    return None
            elif line == "" or line.startswith(" "):
                old_left -= 1
                new_left -= 1
                if old_left < 0 or new_left < 0:
                    return None
            elif not line.startswith("\\"):
                return None
            if in_hunk:
                continue
        if line.startswith("@@"):
            counts = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if counts is not None:
                old_left = int(counts.group(2)) if counts.group(2) is not None else 1
                new_left = int(counts.group(4)) if counts.group(4) is not None else 1
                in_hunk, unbounded_hunk = True, False
            elif apply_patch_dialect:
                # The apply-patch dialect: a bare ``@@`` hunk that runs to the
                # next ``***`` marker.
                in_hunk, unbounded_hunk = True, True
            else:
                # Unknown hunk grammar leaves later targets uncheckable.
                return None
            continue
        if line.startswith("*** "):
            # The apply-patch dialect's markers; any of them identifies the
            # dialect, and the file markers carry a target.
            apply_patch_dialect = True
            for marker in _APPLY_PATCH_FILE_MARKERS:
                if line.startswith(marker):
                    path = line[len(marker) :].strip()
                    if not path or '"' in path:
                        return None
                    targets.append(path)
                    break
            continue
        if line.startswith("diff --git "):
            header = line[len("diff --git ") :].split()
            if len(header) != 2 or any('"' in path for path in header):
                return None
            git_headers = True
            for path, prefix in zip(header, ("a/", "b/"), strict=True):
                if path.startswith(prefix):
                    targets.append(path[2:])
                else:
                    targets.append(path)
                    if not path.startswith("/") and "/" in path:
                        targets.append(path.split("/", 1)[1])
            continue
        if line.startswith(("rename to ", "rename from ", "copy to ", "copy from ")):
            prefix = next(
                marker
                for marker in ("rename to ", "rename from ", "copy to ", "copy from ")
                if line.startswith(marker)
            )
            path = line[len(prefix) :].strip()
            if not path or '"' in path:
                return None
            targets.append(path)
            continue
        if line.startswith(("--- ", "+++ ")):
            path = line[4:].split("\t", 1)[0].strip()
            if path == "/dev/null":
                continue
            if not path or '"' in path:
                return None
            prefix = "a/" if line.startswith("--- ") else "b/"
            if path.startswith(prefix):
                if not git_headers:
                    targets.append(path)
                targets.append(path[2:])
            else:
                targets.append(path)
                if git_headers and not path.startswith("/") and "/" in path:
                    targets.append(path.split("/", 1)[1])
    if in_hunk and not unbounded_hunk and (old_left > 0 or new_left > 0):
        # A truncated hunk leaves an unknown remainder of the diff unread.
        return None
    return targets


def _unknown_target_key(key: object) -> bool:
    if not isinstance(key, str):
        return True
    key = key.lower().replace("_", "")
    return key in {
        "target",
        "targets",
        "resource",
        "resources",
        "file",
        "files",
    } or key.endswith(("url", "uri", "path", "paths", "filename", "filenames"))


_CHANGE_TARGET_KEYS: tuple[str, ...] = ("path", "move_path", "movePath", *_MOVE_DESTINATION_KEYS)
_CHANGE_DIFF_KEYS: tuple[str, ...] = ("diff", "patch", "unified_diff", "unifiedDiff")


def _change_record_targets(node: object) -> list[str] | None:
    """Collect the targets a change record carries at any depth, or None if unreadable.

    Path-valued keys contribute their string value. Diff-valued keys contribute the
    targets of the text they carry. A key that names some other target field makes
    the record unreadable.
    """
    targets: list[str] = []
    if isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                nested = _change_record_targets(item)
                if nested is None:
                    return None
                targets.extend(nested)
        return targets
    if not isinstance(node, dict):
        return targets
    for key, value in node.items():
        if key in _CHANGE_TARGET_KEYS:
            if not isinstance(value, str) or not value:
                return None
            targets.append(value)
        elif key in _CHANGE_DIFF_KEYS:
            if not isinstance(value, str) or not value:
                return None
            parsed = _patch_text_file_targets(value)
            if not parsed:
                return None
            targets.extend(parsed)
        elif _unknown_target_key(key):
            return None
        elif isinstance(value, (dict, list)):
            nested = _change_record_targets(value)
            if nested is None:
                return None
            targets.extend(nested)
    return targets


def _collect_file_targets(tool_call: _AcpJsonObject, args: _AcpJsonObject) -> list[str] | None:
    """Collect every filesystem target, or return None when any is uncheckable."""
    targets: list[str] = []
    path_keys = (*_PATH_LIKE_ARG_KEYS, "source", *_MOVE_DESTINATION_KEYS)

    if any(_unknown_target_key(key) for key in tool_call if key not in {"locations"}):
        return None
    for key, value in args.items():
        if key in path_keys:
            if not isinstance(value, str) or not value:
                return None
            targets.append(value)
        elif key != "paths" and _unknown_target_key(key):
            return None
    cached_paths = args.get("paths")
    if cached_paths is not None:
        # Targets a prior announcement of this call already established.
        if not isinstance(cached_paths, list):
            return None
        for path in cached_paths:
            if not isinstance(path, str) or not path:
                return None
            targets.append(path)
    locations = tool_call.get("locations")
    if locations is not None:
        if not isinstance(locations, list):
            return None
        for location in locations:
            if isinstance(location, dict) and any(
                _unknown_target_key(key) for key in location if key != "path"
            ):
                return None
            path = location.get("path") if isinstance(location, dict) else None
            if not isinstance(path, str) or not path:
                return None
            targets.append(path)
    content = tool_call.get("content")
    if content is not None:
        # ACP diff content blocks carry their own ``path``; other block kinds
        # (text / terminal) name no filesystem target.
        if not isinstance(content, list):
            return None
        for block in content:
            if not isinstance(block, dict):
                return None
            if block.get("type") == "diff":
                if any(_unknown_target_key(key) for key in block if key != "path"):
                    return None
                path = block.get("path")
                if not isinstance(path, str) or not path:
                    return None
                targets.append(path)
    changes = args.get("changes")
    if changes is not None:
        if not isinstance(changes, dict):
            return None
        for path, change in changes.items():
            if not isinstance(path, str) or not path:
                return None
            targets.append(path)
            if isinstance(change, (dict, list)):
                nested = _change_record_targets(change)
                if nested is None:
                    return None
                targets.extend(nested)
    for key in ("diff", "patch"):
        diff = args.get(key)
        if diff is None:
            continue
        if not isinstance(diff, str) or not diff:
            return None
        parsed = _patch_text_file_targets(diff)
        if not parsed:
            return None
        targets.extend(parsed)
    deduped: list[str] = []
    for target in targets:
        if (
            not target
            or target.startswith("~")
            or "\x00" in target
            or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target)
        ):
            return None
        if target not in deduped:
            deduped.append(target)
    return deduped


def _canonicalize_tool_args(
    name: str, args: _AcpJsonObject, tool_call: _AcpJsonObject
) -> tuple[str, _AcpJsonObject] | None:
    """Normalize policy arguments and require complete command or file targets."""
    required = _CANONICAL_TOOL_REQUIRED_ARGS.get(name)
    if required is None:
        return name, args
    normalized = dict(args)
    if required == "command":
        command = args.get("command")
        if isinstance(command, str) and command:
            return name, args
        if (
            isinstance(command, (list, tuple))
            and command
            and all(isinstance(token, str) and token for token in command)
        ):
            normalized["command"] = shlex.join(command)
            normalized["command_argv"] = list(command)
            return name, normalized
        return None
    targets = _collect_file_targets(tool_call, args)
    if not targets:
        return None
    if any(isinstance(args.get(key), str) for key in ("source", *_MOVE_DESTINATION_KEYS)) or (
        isinstance(tool_call.get("kind"), str) and tool_call.get("kind") == "move"
    ):
        # A move rewrites two endpoints; a single established one is not enough.
        sources = [
            value
            for value in (args.get(key) for key in _MOVE_SOURCE_KEYS)
            if isinstance(value, str) and value
        ]
        destinations = [
            value
            for value in (args.get(key) for key in _MOVE_DESTINATION_KEYS)
            if isinstance(value, str) and value
        ]
        if not sources or not destinations:
            return None
    normalized["paths"] = targets
    if not isinstance(normalized.get("path"), str) or not normalized.get("path"):
        normalized["path"] = targets[0]
    return name, normalized


def _dedupe_targets(paths: list[Any]) -> list[Any]:
    """Order-preserving union; unhashable entries fail closed in validation.

    Repeated merges for one call union their targets rather than concatenating
    them, so an unchanged set never grows.
    """
    seen: set[Any] = set()
    result: list[Any] = []
    for path in paths:
        try:
            if path in seen:
                continue
            seen.add(path)
        except TypeError:
            pass
        result.append(path)
    return result


def _protocol_identity(
    tool_call: _AcpJsonObject,
    bridge_names: dict[str, str] | None = None,
    *,
    machine: str | None = None,
    args: _AcpJsonObject | None = None,
) -> tuple[str | None, bool]:
    """Resolve the protocol kind and trusted machine name, never the title."""
    kind = tool_call.get("kind")
    kind_name = _ACP_KIND_TOOL_NAMES.get(kind) if isinstance(kind, str) else None
    candidates = _machine_tool_candidates(tool_call)
    machine = candidates[0] if candidates else machine
    registered = (bridge_names or {}).get(machine or "")
    machine = registered or machine
    if machine == "developer__text_editor":
        operation = (args or {}).get("command")
        if operation is None:
            return None, False
        machine_name = "sys_os_read" if operation == "view" else "sys_os_edit"
    elif machine in _NATIVE_SEARCH_TOOL_NAMES:
        machine_name = machine
    else:
        machine_name = _NATIVE_TOOL_CANONICAL.get(machine or "")
        if registered and machine_name is None:
            machine_name = {
                "sys_os_read": "sys_os_read",
                "sys_os_edit": "sys_os_edit",
                "sys_os_write": "sys_os_edit",
                "sys_os_shell": "sys_os_shell",
            }.get(registered, registered)
    machine_class = "sys_os_read" if machine_name in _NATIVE_SEARCH_TOOL_NAMES else machine_name
    # A registered alias keeps its own identity, even under an execute kind.
    alias = bool(registered) and machine_class not in {
        "sys_os_read",
        "sys_os_edit",
        "sys_os_shell",
    }
    if kind_name is not None and machine_name is not None and kind_name != machine_class:
        if not (alias and kind_name == "sys_os_shell"):
            return None, True
    resolved = machine_name or kind_name
    command = (args or {}).get("command")
    if (
        machine_name is None
        and resolved not in {None, "sys_os_shell"}
        and isinstance(command, (str, list, tuple))
        and command
    ):
        # a non-execute kind with a ``command`` is ambiguous.
        return None, True
    return resolved, False


def _compatible_kinds(first: str, second: str, cached_name: str | None) -> bool:
    if first == second:
        return True
    prior_class = _ACP_KIND_TOOL_NAMES.get(first)
    if prior_class is None:
        prior_class = "sys_os_read" if cached_name in _NATIVE_SEARCH_TOOL_NAMES else cached_name
    return prior_class is not None and prior_class == _ACP_KIND_TOOL_NAMES.get(second)


def _retain_kind(cached: str | None, current: object) -> str | None:
    if (
        isinstance(current, str)
        and current
        and (
            cached is None
            or current == "move"
            or (cached not in _ACP_KIND_TOOL_NAMES and current in _ACP_KIND_TOOL_NAMES)
        )
    ):
        return current
    return cached


# Idle (time-without-progress) timeout for a prompt turn, in seconds.
# Some ACP agents stay silent while an external interaction is pending, so
# this is configurable. Parsing is import-time and fail-loud: a malformed,
# non-positive, or non-finite value aborts the ACP child at startup.
_PROMPT_TIMEOUT_ENV = "HARNESS_ACP_PROMPT_TIMEOUT_S"
_PROMPT_TIMEOUT_ERR = f"{_PROMPT_TIMEOUT_ENV} must be a positive finite number of seconds"
try:
    _PROMPT_TIMEOUT_SECONDS = float(os.environ.get(_PROMPT_TIMEOUT_ENV, "300"))
except ValueError as exc:
    raise ValueError(_PROMPT_TIMEOUT_ERR) from exc
if not math.isfinite(_PROMPT_TIMEOUT_SECONDS) or _PROMPT_TIMEOUT_SECONDS <= 0:
    raise ValueError(_PROMPT_TIMEOUT_ERR)

# How much of a reply's opening text is checked for an agent's error shape.
_TURN_ERROR_PROBE_CHARS = 200
# Queued by the reader when one of the open turn's prompts answers.
_PROMPT_ANSWERED_KEY = "_omnigent_prompt_answered"

# Idle timeout for the initial ACP handshake (initialize / session setup).
_INIT_TIMEOUT_SECONDS = 30.0

# Agent stderr kept for diagnostics: how many trailing lines to retain, how many
# to quote in a turn error, and the per-line cap (a chatty CLI can emit one
# enormous line, and the error goes in a UI toast).
_STDERR_RING_LINES = 20
_STDERR_QUOTED_LINES = 5
_STDERR_LINE_LIMIT = 500
_STDERR_QUOTED_LIMIT = 1000

# ACP protocol version this executor targets (matches Goose 1.38 / Qwen).
_PROTOCOL_VERSION = 1


@dataclass(frozen=True)
class AcpAgentConfig:
    """Identity of the ACP agent this executor drives.

    :param command: The command to launch, e.g. ``"gemini --experimental-acp"``.
        Split with :func:`shlex.split` into an argv and exec'd directly (never
        via a shell), so quoting works but ``$VAR`` / pipes / redirects do not.
    :param name: Human label for logs / elicitation cards (e.g. ``"Gemini CLI"``).
    :param model: Optional model id, applied to the live session when a turn
        carries no per-turn pick — via ``session/set_model`` for agents that
        advertise a model catalog in ``session/new``, else via the ``model``
        session config option. With :attr:`send_model_in_session_new` it is
        also sent in ``session/new`` itself. Unset means the agent keeps the
        model from its own config or from flags in ``command``.
    :param session_id_mode: ``"server"`` — the agent assigns the session id and
        we adopt it (Goose); ``"client"`` — we generate the id and send it
        (Qwen). Defaults to ``"server"``, the ACP-idiomatic shape.
    :param send_model_in_session_new: Send a non-standard ``model`` field in
        ``session/new``. Off by default because a strict agent may reject unknown
        params; enable per-agent for Qwen-shaped agents that honor it.
    :param omnigent_mcp: Expose Omnigent's builtin tools to the agent via
        ``session/new.mcpServers`` (the shared ``serve-mcp`` relay). On by
        default; the global ``OMNIGENT_ACP_MCP=0`` kill switch also disables it.
    :param env_passthrough: Environment variable *names* this agent may read at
        spawn, e.g. ``("XAI_API_KEY",)``. The spawn env is deny-by-default and
        this executor drives an arbitrary agent, so it cannot infer the family
        the agent authenticates with — an agent that reads a variable must name
        it here, in ``os_env.sandbox.env_passthrough``, or in the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. Names only; values come from the
        host environment.
    :param permission_mode: Omnigent permission stance, e.g. ``"auto"``
        (default) or ``"bypassPermissions"``. ``bypassPermissions`` skips the
        human approval card for a request no policy had an opinion on, matching
        claude-sdk's ``can_use_tool`` gate. Other modes change only what a vendor
        stance answers without a card (:class:`AcpPermissionStance`). Policy still
        runs in every mode, so a DENY still blocks and an explicit ASK still prompts.
    :param inject_system_prompt: Fold the Omnigent system prompt into the first
        ACP turn (ACP has no dedicated system-prompt field). On by default. Set
        to ``False`` for agents like Pi forks (``omp``) that fully own their own
        system prompt: those agents prepend Omnigent's text to the user message,
        which can confuse their internal Claude model into emitting XML tool-call
        fragments (``</function></tool_call>``) when there is no MCP relay
        backing the described tools. Disabling injection leaves the first turn as
        plain user content and lets the agent's own system prompt take effect
        unmodified. When ``omnigent_mcp`` is ``False`` and the agent manages its
        own context, setting this to ``False`` is strongly recommended.
    :param available_models: Curated model ids from the agent's explicitly bound
        provider (``HARNESS_ACP_MODEL_LIST``). Empty (the default) means nothing was
        curated: every model the agent accepts is allowed. When set, warm
        ``session/set_config_option`` switches to ids outside the list are
        withheld — the ACP counterpart of pi-native's ``enabledModels`` scoping
        (the vendor CLI owns its own picker, so the gate sits at the switch).
    :param env_unset: Environment variable *names* stripped from the spawn env
        handed to the vendor CLI (``HARNESS_ACP_ENV_UNSET``). Operator-declared:
        some CLIs activate built-in providers on the mere presence of a
        credential variable (any value), e.g. dummy tokens other harnesses
        project — scrubbing them keeps the CLI's own picker from bypassing the
        curated set. Applied on top of the deny-by-default allowlist, so a name
        can be both passed through and later removed deliberately. Empty (the
        default) means no scrubbing.
    :param default_model: Model to restore when a per-turn override is cleared.
        ``None`` preserves the launch-model fallback; an empty string uses the
        model originally reported by the ACP session.
    :param auth_method_id: ACP auth method to send when ``session/new`` requires
        authentication. ``None`` picks the first advertised method that does not
        need a browser.
    :param spawn_env: Variables set in the agent's environment on top of the
        allowlisted host environment, e.g. a credential resolved by a vendor
        extension.
    """

    command: str
    name: str = "ACP agent"
    model: str | None = None
    session_id_mode: str = "server"
    send_model_in_session_new: bool = False
    omnigent_mcp: bool = True
    env_passthrough: tuple[str, ...] = ()
    permission_mode: str = "auto"
    inject_system_prompt: bool = True
    available_models: tuple[str, ...] = ()
    env_unset: tuple[str, ...] = ()
    default_model: str | None = None
    auth_method_id: str | None = None
    spawn_env: dict[str, str] = field(default_factory=dict, repr=False)


class _AcpModelSwitchError(RuntimeError):
    """A rejected model selection, before the ACP prompt is sent."""


@dataclass
class _PromptTurn:
    """One ``session/prompt`` request on the live session, belonging to the open turn.

    :param request_id: The JSON-RPC id the prompt was sent under.
    :param future: Resolves with the agent's response (``stopReason`` or ``error``).
    :param blocks: The prompt's content blocks, kept so a refused steer can be resent.
    :param input_item_id: The persisted user item the prompt carries, or ``None``.
    :param steered: ``True`` for a message sent into a turn that was already running.
    """

    request_id: int
    future: asyncio.Future[_AcpJsonObject]
    blocks: list[_AcpJsonObject]
    input_item_id: str | None
    steered: bool = False


def _answered_with_error(prompt: asyncio.Future[_AcpJsonObject]) -> bool:
    """Whether a prompt was answered with a JSON-RPC error rather than a transport failure."""
    return prompt.done() and prompt.exception() is None and "error" in prompt.result()


class _AcpRequestError(Exception):
    """A handler failure to return as a JSON-RPC error on a server request.

    Carries the JSON-RPC ``code`` / ``message`` so the dispatch in
    :meth:`AcpExecutor._respond_to_agent_request` can build the error reply
    without each handler assembling the wire envelope itself.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _looks_like_missing_file(message: str) -> bool:
    """Heuristic: does an os_env error message indicate a missing path?

    The os_env helper returns failures as ``{"error": "<str>"}`` rather than
    typed exceptions, so the message text is the only signal that a read missed
    because the file is absent. Used to map onto the ENOENT code so the model
    sees "file not found".
    """
    lowered = message.lower()
    return (
        "no such file" in lowered
        or "errno 2" in lowered
        or "not found" in lowered
        or "does not exist" in lowered
    )


def _inline_text_file_data(file_data: object) -> str:
    """Decode a text ``input_file`` ``file_data`` data URI into inline text.

    ``input_file`` blocks may carry a ``data:<mime>;base64,<payload>`` URI. Text
    files are decoded so the model sees their content; binary files (PDF, images)
    can't be inlined and return ``""``. A bare, non-data-URI string is treated as
    already-inline text.
    """
    if not isinstance(file_data, str) or not file_data:
        return ""
    if not file_data.startswith("data:"):
        return file_data
    try:
        import base64

        meta, b64 = file_data.split(",", 1)
        mime = meta.split(";")[0].replace("data:", "")
        if not mime.startswith("text/"):
            return ""
        return base64.b64decode(b64).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 — best-effort; never break a turn on a bad URI
        return ""


def _parse_image_data_uri(data_uri: object) -> tuple[str, str] | None:
    """Split an ``image/*`` ``data:`` URI into ``(mime_type, base64_payload)``.

    Returns ``None`` for anything that isn't an inline ``image/*`` data URI
    (external URLs are never fetched — SSRF).
    """
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        return None
    try:
        meta, payload = data_uri.split(",", 1)
    except ValueError:
        return None
    mime = meta.split(";")[0].replace("data:", "")
    if not mime.startswith("image/") or not payload:
        return None
    return mime, payload


def _select_option_values(options: object) -> list[tuple[str, str]]:
    """``(value, name)`` pairs from a select config option, flattening groups."""
    pairs: list[tuple[str, str]] = []
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict):
            continue
        if isinstance(option.get("options"), list):
            pairs.extend(_select_option_values(option["options"]))
            continue
        value, name = option.get("value"), option.get("name")
        if isinstance(value, str) and value:
            pairs.append((value, name if isinstance(name, str) and name else value))
    return pairs


def _tool_name(tool_call: _AcpJsonObject) -> str | None:
    """The tool's machine name from a ``tool_call`` (or permission ``toolCall``).

    Antigravity sends the tool's own name in ``name`` (``run_command``) and display
    text in ``title`` (the command line), so ``name`` wins when present; the
    portable ``title`` / ``kind`` cover agents that send only those.
    """
    for key in ("name", "title", "kind"):
        value = tool_call.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_auth_required_error(error: object) -> bool:
    """True when a JSON-RPC error object says authentication is required.

    Matches the ACP auth-required error code and, as a fallback for agents
    that use a generic code, an "authentication required" message.
    """
    if not isinstance(error, dict):
        return False
    if error.get("code") == _ACP_AUTH_REQUIRED_CODE:
        return True
    message = error.get("message")
    return isinstance(message, str) and "authentication required" in message.lower()


def _unattended_auth_method_id(initialize_result: _AcpJsonObject) -> str | None:
    """Pick a non-browser ACP auth method, or ``None`` if none is advertised.

    Prefers ``_meta.defaultAuthMethodId`` (Grok sets this to ``cached_token``
    when ``auth.json`` loaded) and otherwise the first method that is not a
    known interactive login id. Entries without a string ``id`` are skipped.
    """
    methods = initialize_result.get("authMethods")
    if not isinstance(methods, list) or not methods:
        return None
    ids = [
        method.get("id")
        for method in methods
        if isinstance(method, dict) and isinstance(method.get("id"), str)
    ]
    meta = initialize_result.get("_meta")
    default = meta.get("defaultAuthMethodId") if isinstance(meta, dict) else None
    if (
        isinstance(default, str)
        and default in ids
        and default not in _ACP_INTERACTIVE_AUTH_METHODS
    ):
        return default
    for method_id in ids:
        if method_id not in _ACP_INTERACTIVE_AUTH_METHODS:
            return method_id
    return None


def _resolve_cwd(cwd: str | None, *, session_id: str | None = None) -> str:
    """Resolve and validate the working directory for the ACP agent subprocess.

    Called from :meth:`AcpExecutor.__init__` (where *cwd* may be ``None``) and
    from :meth:`AcpExecutor._start_process` (where *cwd* is always a string, to
    re-validate before every spawn and respawn). Raises a clear
    :class:`RuntimeError` so the failure goes through the normal startup-error
    path and surfaces with the harness-log suffix.

    On Linux, reads ``/proc/self/cwd`` to recover a deleted inherited path
    (shown as ``<path> (deleted)``).

    :param cwd: Caller-supplied directory, or ``None`` to inherit from the process.
    :param session_id: Session id for the structured WARNING, when available.
    :returns: The resolved working directory path.
    :raises RuntimeError: When the directory is missing or the process cwd was deleted.
    """
    if cwd is not None:
        if not os.path.isdir(cwd):
            logger.warning(
                "acp executor cwd does not exist: %s",
                cwd,
                extra=debug_event(
                    "acp_executor_cwd_missing",
                    session_id=session_id,
                    cwd=cwd,
                    reason="not_a_directory",
                ),
            )
            raise RuntimeError(f"ACP executor working directory does not exist: {cwd!r}")
        return cwd

    try:
        return os.getcwd()
    except FileNotFoundError:
        deleted_path: str | None = None
        with contextlib.suppress(OSError):
            deleted_path = os.readlink("/proc/self/cwd").removesuffix(" (deleted)")
        path_detail = f" ({deleted_path})" if deleted_path else ""
        logger.warning(
            "acp executor inherited working directory was deleted%s",
            path_detail,
            extra=debug_event(
                "acp_executor_cwd_missing",
                session_id=session_id,
                cwd=deleted_path,
                reason="inherited_cwd_deleted",
            ),
        )
        raise RuntimeError(
            f"Runner working directory was deleted{path_detail}; "
            "restart the runner in a valid directory or pass an explicit cwd"
        ) from None


def _resolve_policy_cwd(
    cwd: str | None, os_env: OSEnvSpec | None, *, session_id: str | None = None
) -> str:
    """Give confined sessions fixed guidance when their working directory is unavailable."""
    sandbox_requested = os_env is not None and (
        os_env.sandbox is None or os_env.sandbox.type != "none"
    )
    with harness_sandbox_preparation() if sandbox_requested else contextlib.nullcontext():
        try:
            return _resolve_cwd(cwd, session_id=session_id)
        except RuntimeError as exc:
            if not sandbox_requested:
                raise
            raise HarnessSandboxValidationError(str(exc), reason="cwd_unavailable") from exc


def _inside_workspace(path: object, workspace: Path) -> bool:
    """Whether *path* (relative to *workspace*, or a ``file://`` URI) resolves inside it.

    Anything under a ``.git`` directory, in any case, counts as outside.
    """
    if not isinstance(path, str) or not path:
        return False
    if path.startswith("file://"):
        path = unquote(urlparse(path).path)
    elif "://" in path:
        return False
    try:
        target = (workspace / Path(path).expanduser()).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if not target.is_relative_to(workspace):
        return False
    return all(part.casefold() != ".git" for part in target.relative_to(workspace).parts)


def _handoff_resource(document: str, omnigent_session_id: str | None) -> _AcpJsonObject:
    """An embedded Markdown resource carrying *document*, named for the Omnigent session."""
    session_part = f"session/{quote(omnigent_session_id, safe='')}/" if omnigent_session_id else ""
    return {
        "type": "resource",
        "resource": {
            "uri": f"omnigent://{session_part}handoff.md",
            "mimeType": "text/markdown",
            "text": document,
        },
    }


class AcpExecutor(Executor):
    """Executor that drives any ACP agent over JSON-RPC 2.0 on stdio."""

    def __init__(
        self,
        config: AcpAgentConfig,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        *,
        extension: AcpExtension = NO_ACP_EXTENSION,
    ) -> None:
        """Initialize the generic ACP executor.

        :param config: The agent to drive (command + protocol knobs).
        :param cwd: Working directory for the agent subprocess. ``None`` inherits
            the caller's cwd.
        :param os_env: Environment / sandbox spec. When its ``sandbox`` is not
            ``"none"``, the whole agent process tree is wrapped in the platform
            sandbox (bwrap/seatbelt) at spawn — see :meth:`_sandbox_launch_path`.
        :param extension: Vendor behavior for the agent being driven, injected by
            that vendor's harness wrap (e.g.
            a vendor wrap). The default is protocol-only,
            so the generic ``acp`` harness reads no vendor field.
        """
        self._config = config
        self._extension = extension
        self._cwd = _resolve_policy_cwd(cwd, os_env)
        self._os_env = os_env
        # Advertise ``clientCapabilities.fs`` so the agent delegates file
        # reads/writes back to us (executed through the Omnigent OSEnvironment,
        # which enforces the spec's sandbox read/write roots). Enabled only when
        # an os_env is configured and it isn't a ``fork`` env — a forked env
        # operates on a *copied* tree whose path diverges from the agent's cwd.
        self._fs_delegation: bool = os_env is not None and not bool(getattr(os_env, "fork", False))
        self._os_environment: OSEnvironment | None = None

        # Session config options the agent advertises (``mode``, ``model``, …)
        # and the live model value, both learned from ``config_option_update``.
        self._config_option_ids: set[str] = set()
        self._active_model: str | None = None
        self._model_config_option_id: str | None = None
        self._initial_model: str | None = None
        # Latches off once an agent proves it can't warm-switch, so we don't
        # retry a failing request on every turn.
        self._model_switch_supported: bool = True

        # Parsed argv; the first token is the binary we resolve / sandbox.
        self._argv: list[str] = shlex.split(config.command)
        if not self._argv:
            raise ValueError("AcpAgentConfig.command is empty")

        self._proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[_AcpJsonObject] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        # Last few agent stderr lines, attached to a startup failure. An agent
        # that dies or stalls during the handshake usually explains why on
        # stderr ("no API key", "unknown flag"), and that text is the whole
        # diagnosis; without it the turn error names only the stalled RPC.
        self._recent_stderr: deque[str] = deque(maxlen=_STDERR_RING_LINES)
        # Serializes stdin writes: run_turn (prompt / request replies) and the
        # adapter's interrupt_session() write from different tasks.
        self._write_lock = asyncio.Lock()

        self._rpc_id: int = 0
        self._pending: dict[int, asyncio.Future[_AcpJsonObject]] = {}
        self._active_prompt_request_id: int | None = None
        self._cancel_grace_deadline: float | None = None

        self._session_id: str | None = None
        self._initialized: bool = False
        self._image_supported: bool = False
        # Whether ``initialize`` accepted embedded resources in a prompt.
        self._embedded_context_supported: bool = False
        # Set from the initialize result when the extension says the agent steers a
        # running turn with the next prompt; cleared with the handshake state.
        self._steering_supported: bool = False
        # The live turn's session/prompt requests while it is open, else ``None``.
        self._turn_prompts: dict[int, _PromptTurn] | None = None
        # One-way latch per subprocess: set after a successful ACP
        # ``authenticate``; reset on restart so a fresh process re-auths.
        self._authenticated: bool = False
        # ``initialize.result`` snapshot advertising auth (``authMethods`` +
        # ``_meta.defaultAuthMethodId``); consumed only when ``session/new``
        # actually reports that authentication is required.
        self._auth_advertisement: _AcpJsonObject = {}
        self._system_prompt_sent: bool = False
        # Set when session/new carried the system prompt through the extension's
        # ``_meta``, so the first turn does not fold it in again.
        self._system_prompt_in_session: bool = False
        # The system prompt ``session/new`` may carry in ``_meta``, set by ``run_turn``
        # so subclasses can override ``_ensure_session`` without arguments.
        self._session_new_system_prompt: str = ""
        # Model ids the agent listed in ``session/new.models.availableModels``.
        # Non-empty means the agent selects models through ``session/set_model``
        # rather than a ``model`` session config option.
        self._session_model_ids: set[str] = set()
        # The agent's own model list as ``(id, display name)``, for the picker;
        # ``None`` until the agent advertises one.
        self._advertised_models: list[tuple[str, str]] | None = None

        # ACP toolCallId → tool name / rawInput from the originating tool_call, so
        # a later tool_call_update can close the right tool card, and a permission
        # request that names only the id can still say what is about to run.
        self._tool_names: dict[str, str] = {}
        self._tool_inputs: dict[str, _AcpJsonObject] = {}
        # toolCallId → the canonical
        # protocol-derived identity of the originating tool_call, for
        # a bare permission request that names only the id. Display names above
        # stay title-first; this cache never stores a display ``title``.
        self._tool_identities: dict[str, str] = {}
        # The originating protocol kind (the cached move contract still needs
        # both endpoints), and the ids whose protocol statements conflicted or
        # carried unparseable targets — those fail closed, never cache-resolved.
        self._tool_kinds: dict[str, str] = {}
        self._tool_machines: dict[str, str] = {}
        self._tool_unresolvable: set[str] = set()
        self._pending_targets: dict[str, list[str] | None] = {}
        self._tool_owners: dict[str, str] = {}
        self._tool_owner_collisions: set[str] = set()
        # The agent's own ``name`` and ``kind`` per announced call, and the files it
        # names, so a bare permission request is judged like a full one.
        self._tool_fields: dict[str, dict[str, str]] = {}
        self._tool_locations: dict[str, list[object]] = {}

        # Context-window size (tokens) reported via ``usage_update``; surfaced by
        # :meth:`max_context_tokens` so the UI context meter fills.
        self._context_window: int | None = None

        # Bridges the ExecutorAdapter installs (by attribute) so the agent's
        # mid-turn ``session/request_permission`` routes through Omnigent's
        # TOOL_CALL policy + human-consent elicitation. ``None`` → no bridge
        # wired (standalone / unit tests) → permission falls back to allow.
        self._policy_evaluator: _PolicyEvaluator | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        self._elicitation_choice_handler: _ElicitationChoiceHandler | None = None
        # Adapter-injected tool-execution bridge (the same ``_tool_executor``
        # attribute the SDK harnesses use); backs the Omnigent MCP relay.
        self._tool_executor: _ToolExecutor | None = None

        # Omnigent-tool MCP bridge — exposes builtin tools to the agent via
        # session/new.mcpServers (lazily started at first session; torn down in
        # :meth:`close`). ``_omnigent_tools`` is captured each turn for the relay.
        self._mcp = OmnigentAcpMcp(label=config.name)
        self._omnigent_tools: list[ToolSpec] = []
        # Tool names the agent can use to reach the Omnigent MCP bridge, snapshotted
        # from what session/new advertised. Empty means nothing is a bridge call.
        self._bridge_tool_aliases: frozenset[str] = frozenset()
        self._bridge_tool_names: dict[str, str] = {}
        # The relay's server names and the tools it serves, from the same snapshot.
        self._bridge_servers: frozenset[str] = frozenset()
        self._bridge_tools: frozenset[str] = frozenset()
        # A stance trusts agy's ``mcp_<server>_<tool>`` names, which another server can mimic
        # (``omnigent_sys`` + ``journal_read``), so its relay takes a name set per session.
        # It is as long as ``omnigent``, so the tool names agy builds don't grow.
        self._relay_server_name: str | None = (
            f"omni{secrets.token_hex(2)}" if extension.permission_stance is not None else None
        )

    # ------------------------------------------------------------------
    # Low-level ACP transport
    # ------------------------------------------------------------------

    async def _start_process(self) -> None:
        """Start the configured ACP agent as an asyncio subprocess.

        The StreamReader limit is raised to 16 MiB so a large ``session/new``
        response or tool-output line can't hit the default 64 KiB per-line cap.
        """
        # Re-validate cwd before every spawn and respawn: the workspace may have
        # been deleted after __init__, and this error flows through
        # _startup_error_message so the UI also shows the harness-log path.
        _resolve_policy_cwd(self._cwd, self._os_env, session_id=self._session_id)
        # Relative paths also require an available inherited process directory.
        if not os.path.isabs(self._cwd):
            _resolve_policy_cwd(None, self._os_env, session_id=self._session_id)
        # Reset handshake state: this may be a restart after the previous
        # subprocess died. ``_initialized`` is a one-way latch.
        self._initialized = False
        self._image_supported = False
        self._embedded_context_supported = False
        self._steering_supported = False
        self._authenticated = False
        self._auth_advertisement = {}
        env = self._build_spawn_env()
        launch_path, argv = self._sandbox_launch(tuple(env.keys()))
        _STREAM_LIMIT = 16 * 1024 * 1024
        self._proc = await asyncio.create_subprocess_exec(
            launch_path,
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=self._cwd,
            limit=_STREAM_LIMIT,
            # Own session/group: the sandbox launcher forks the real agent,
            # and without a group boundary teardown reaches only the wrapper.
            **_proc.spawn_kwargs(),
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    def _sandbox_launch(self, spawn_env_names: tuple[str, ...]) -> tuple[str, list[str]]:
        """Return ``(launch_path, argv)`` — sandbox launcher or the bare binary.

        When ``os_env.sandbox`` requests confinement, wraps the agent binary in
        the platform sandbox so its whole process tree runs confined to the
        spec's read/write roots. Requested sandbox failures prevent startup.

        ponytail: a sandboxed *generic* agent gets only its binary dir (read),
        the cwd, and private scratch space (write) — we can't know an arbitrary agent's config
        dir. An agent that must write its own config under a sandbox needs
        ``sandbox: none`` (the default) for now; per-agent write roots is a
        documented follow-up.
        """
        binary = self._argv[0]
        rest = self._argv[1:]
        os_env = self._os_env
        if os_env is None:
            return binary, rest
        with harness_sandbox_preparation():
            cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
            validate_harness_sandbox(os_env, "ACP", cwd=cwd)
            sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
            if sandbox_spec.type == "none":
                return binary, rest
            from .sandbox import (
                create_exec_launcher,
                resolve_sandbox,
                with_additional_read_roots,
                with_spawn_env_allowlist,
            )

            sandbox = resolve_sandbox(os_env, cwd)
            if not sandbox.active:
                raise OSError("ACP requires an active sandbox for the requested policy")
            resolved_bin = Path(binary)
            if resolved_bin.parent != Path(".") and resolved_bin.exists():
                sandbox = with_additional_read_roots(sandbox, [resolved_bin.resolve().parent])
            sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
            return create_exec_launcher(binary, sandbox, cwd=str(cwd)), rest

    def _startup_error_message(self, exc: BaseException) -> str:
        """Describe a handshake failure, quoting the agent's own stderr.

        Builds on :func:`describe_exception` (which keeps a bare
        ``TimeoutError`` from rendering blank), then appends what the agent
        printed — that text ("no API key", "unknown flag") is usually the actual
        diagnosis — and the log file so the full traceback is findable.
        """
        detail = describe_exception(exc)
        if self._recent_stderr:
            tail = " | ".join(list(self._recent_stderr)[-_STDERR_QUOTED_LINES:])
            # Cap here too, not just per line in the reader: this string ends up
            # in a UI toast, and the ring can hold several long lines.
            if len(tail) > _STDERR_QUOTED_LIMIT:
                tail = tail[:_STDERR_QUOTED_LIMIT] + "...[truncated]"
            detail = f"{detail}; {self._config.name} stderr: {tail}"
        log_path = current_process_log_path()
        if log_path is not None:
            detail = f"{detail} (harness log: {display_log_path(log_path)})"
        return detail

    async def _read_stderr(self) -> None:
        """Continuously drain the agent's stderr, logging each line at debug.

        Prevents a chatty CLI from filling the OS pipe buffer (~64 KiB) and
        stalling the turn. Also retains the trailing lines so a startup failure
        can quote what the agent said before it gave up.
        """
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw_line = await self._proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    if len(line) > _STDERR_LINE_LIMIT:
                        line = line[:_STDERR_LINE_LIMIT] + "...[truncated]"
                    self._recent_stderr.append(line)
                    logger.debug("acp[%s] stderr: %s", self._config.name, line)
        except asyncio.CancelledError:
            # Expected: close() cancels this reader task on teardown.
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] stderr reader stopped: %s", self._config.name, exc)

    async def _read_stdout(self) -> None:
        """Continuously read NDJSON lines from the agent's stdout.

        Responses (``id`` + no ``method``) resolve the matching ``_pending``
        future; notifications and server-initiated requests go on ``_queue`` for
        ``run_turn`` to consume.
        """
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    # EOF — the subprocess exited. Wake in-flight futures so
                    # run_turn fails fast instead of blocking until idle timeout.
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_exception(EOFError("ACP subprocess closed stdout"))
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: _AcpJsonObject = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(
                        "acp[%s]: non-JSON stdout line: %r", self._config.name, line[:200]
                    )
                    continue

                msg_id = msg.get("id")
                # Match a response by "id + no method": the agent's own requests
                # (session/request_permission) also carry an id, so the method
                # check prevents a colliding request from mis-resolving our future.
                if msg_id is not None and "method" not in msg and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if msg_id == self._active_prompt_request_id:
                        # run_turn may already be cancelled when the response arrives.
                        error = msg.get("error")
                        if isinstance(error, dict):
                            logger.debug(
                                "acp[%s] session/prompt %s error code=%s message=%s",
                                self._config.name,
                                msg_id,
                                error.get("code"),
                                error.get("message"),
                            )
                        else:
                            result = msg.get("result", {})
                            reason = result.get("stopReason") if isinstance(result, dict) else None
                            logger.debug(
                                "acp[%s] session/prompt %s stopReason=%s",
                                self._config.name,
                                msg_id,
                                reason,
                            )
                    if not fut.done():
                        fut.set_result(msg)
                    # Marks the answer in stream order: later text replies to a later prompt.
                    turns = self._turn_prompts
                    if turns is not None and msg_id in turns:
                        await self._queue.put({_PROMPT_ANSWERED_KEY: msg_id})
                else:
                    await self._queue.put(msg)
        except (asyncio.CancelledError, EOFError):
            # Expected during shutdown / after the subprocess closes stdout.
            pass
        except Exception as exc:
            logger.exception("acp[%s] stdout reader error: %s", self._config.name, exc)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            await self._queue.put({"type": "error", "message": describe_exception(exc)})

    async def _send(self, msg: _AcpJsonObject) -> None:
        """Write one newline-terminated JSON message to the agent's stdin."""
        assert self._proc and self._proc.stdin
        encoded = (json.dumps(msg) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            await self._proc.stdin.drain()

    async def _rpc(
        self,
        method: str,
        params: _AcpJsonObject,
        timeout: float = _INIT_TIMEOUT_SECONDS,
    ) -> _AcpJsonObject:
        """Send a JSON-RPC 2.0 request and await its response."""
        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut

        await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            # asyncio.TimeoutError carries no message, so a caller reporting it
            # by str() would surface a blank failure. Name the stalled call.
            raise TimeoutError(
                f"ACP agent {self._config.name!r} did not answer {method} "
                f"within {timeout:g}s (command: {self._config.command!r})"
            ) from exc

    # ------------------------------------------------------------------
    # ACP handshake
    # ------------------------------------------------------------------

    def _build_spawn_env(self) -> dict[str, str]:
        """The env handed to the generic ACP subprocess.

        Deny-by-default: base + names declared by the agent's own config, the
        spec's ``os_env.sandbox.env_passthrough``, and the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. No prefix family is
        added because the executor cannot know which vendor an arbitrary ACP
        agent belongs to; an agent that authenticates from a variable names it
        instead, which keeps every *other* provider's secret out.

        Kept as a named builder so the spawn-env canary can drive the real thing
        rather than a hand-copied prefix list. The canary constructs a bare
        executor carrying only what the builder reads, so the agent config is
        read defensively rather than assumed present.
        """
        config = getattr(self, "_config", None)
        env = clean_agent_env(
            allow_prefixes=(),
            extra_allowed=(
                *getattr(config, "env_passthrough", ()),
                *declared_passthrough(self._os_env),
            ),
            deny_exact=getattr(config, "env_unset", ()),
        )
        env.update(getattr(config, "spawn_env", {}))
        return env

    def _warn_initialize_failed(self, reason: str) -> None:
        """Point a failed handshake at the env allowlist.

        A missing credential can look like a protocol fault when the agent
        dies during ``initialize``. Point to the explicit forwarding routes.
        """
        logger.warning(
            "acp initialize failed for %r: %s. If this agent authenticates from an "
            "environment variable, declare it in the agent's env_passthrough, "
            "os_env.sandbox.env_passthrough, "
            "or the host owner's OMNIGENT_RUNNER_ENV_PASSTHROUGH.",
            self._config.command,
            reason,
        )

    @property
    def _delegates_fs_writes(self) -> bool:
        return self._fs_delegation and self._extension.delegate_fs_writes

    async def _ensure_initialized(self) -> None:
        """Perform the ``initialize`` handshake if not already done."""
        if self._initialized:
            return
        try:
            resp = await self._rpc(
                _AGENT_METHOD_INITIALIZE,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "clientInfo": {"name": "omnigent", "version": "1.0"},
                    "clientCapabilities": {
                        "fs": {
                            "readTextFile": self._fs_delegation,
                            "writeTextFile": self._delegates_fs_writes,
                        },
                        "terminal": False,
                    },
                },
                timeout=_INIT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            # Covers the child dying or timing out before it answers.
            self._warn_initialize_failed(str(exc))
            raise
        if "error" in resp:
            message = resp["error"].get("message", resp["error"])
            self._warn_initialize_failed(str(message))
            raise RuntimeError(f"ACP initialize failed: {message}")
        result = resp.get("result") or {}
        prompt_caps = (
            result.get("agentCapabilities", {}).get("promptCapabilities", {})
            if isinstance(result, dict)
            else {}
        )
        self._image_supported = bool(prompt_caps.get("image"))
        self._embedded_context_supported = bool(prompt_caps.get("embeddedContext"))
        # Stash the advertised auth methods but do NOT authenticate here:
        # sending an unsolicited ``authenticate`` would change the handshake
        # for every agent that advertises methods informationally (or is
        # already authenticated via env/disk). ``_ensure_session`` reacts
        # only when ``session/new`` actually demands authentication.
        self._auth_advertisement = result if isinstance(result, dict) else {}
        steers = self._extension.steers_with_prompt
        self._steering_supported = steers is not None and steers(self._auth_advertisement)
        self._initialized = True

    async def _authenticate(self, method_id: str) -> None:
        """Send ACP ``authenticate`` with *method_id* and latch success.

        Called reactively from :meth:`_ensure_session` after ``session/new``
        reports that authentication is required — never proactively, so agents
        whose ``session/new`` already succeeds keep their handshake untouched.
        """
        auth_resp = await self._rpc(
            _AGENT_METHOD_AUTHENTICATE,
            {"methodId": method_id},
            timeout=_INIT_TIMEOUT_SECONDS,
        )
        if "error" in auth_resp:
            error = auth_resp["error"]
            message = error.get("message", error) if isinstance(error, dict) else error
            raise RuntimeError(f"ACP authenticate failed: {message}")
        self._authenticated = True

    async def _authenticate_and_retry_session_new(
        self, resp: _AcpJsonObject, params: _AcpJsonObject
    ) -> _AcpJsonObject:
        """Authenticate with an advertised headless method and retry once.

        Grok Build (``grok agent stdio``) rejects ``session/new`` with
        ``Authentication required`` until the client sends ``authenticate``;
        its ``_meta.defaultAuthMethodId`` (``cached_token`` when
        ``~/.grok/auth.json`` holds a token) completes headlessly. If the
        agent advertises only interactive/browser methods — or a malformed
        list with no usable id — raise a clear diagnosis instead of attempting
        a login that cannot succeed on a headless host. With no advertised
        methods at all, return the original error untouched.
        """
        method_id = self._config.auth_method_id or _unattended_auth_method_id(
            self._auth_advertisement
        )
        if method_id is None:
            if self._auth_advertisement.get("authMethods"):
                error = resp["error"]
                message = error.get("message", error) if isinstance(error, dict) else error
                raise RuntimeError(
                    "ACP session/new requires authentication, but the agent "
                    "advertises no headless auth method (browser-only or "
                    f"malformed authMethods): {message}"
                )
            return resp
        await self._authenticate(method_id)
        return await self._rpc(_AGENT_METHOD_SESSION_NEW, params, timeout=_INIT_TIMEOUT_SECONDS)

    async def _ensure_session(self) -> str:
        """Create (or reuse) an ACP session, returning the session id.

        In ``server`` mode we send only ``cwd`` + ``mcpServers`` and adopt the id
        the agent returns. In ``client`` mode we generate the id and send it.
        ``mcpServers`` carries Omnigent's builtin tools (via the shared serve-mcp
        relay) unless disabled — see :class:`OmnigentAcpMcp`. When the extension
        can carry the turn's system prompt in ``session/new`` ``_meta``, it goes there.
        """
        if self._session_id is not None:
            return self._session_id

        params: _AcpJsonObject = {
            "cwd": self._cwd,
            # ACP requires this field even with no per-session MCP servers; the
            # helper returns [] when Omnigent MCP is disabled.
            "mcpServers": self._session_mcp_servers(),
        }
        client_id: str | None = None
        if self._config.session_id_mode == "client":
            client_id = secrets.token_urlsafe(16)
            params["sessionId"] = client_id
        if self._config.send_model_in_session_new and self._config.model:
            params["model"] = self._config.model
        prompt_meta = self._extension.system_prompt_meta
        system_prompt = self._session_new_system_prompt
        session_meta = (
            prompt_meta(self._auth_advertisement, system_prompt)
            if prompt_meta is not None and system_prompt and self._config.inject_system_prompt
            else None
        )
        if session_meta is not None:
            params["_meta"] = session_meta

        resp = await self._rpc(_AGENT_METHOD_SESSION_NEW, params, timeout=_INIT_TIMEOUT_SECONDS)
        if "error" in resp and not self._authenticated and _is_auth_required_error(resp["error"]):
            resp = await self._authenticate_and_retry_session_new(resp, params)
        if "error" in resp:
            raise RuntimeError(
                f"ACP session/new failed: {resp['error'].get('message', resp['error'])}"
            )
        result = resp.get("result", {})
        server_session_id = result.get("sessionId") if isinstance(result, dict) else None
        session_id = server_session_id or client_id
        if not session_id:
            raise RuntimeError(
                "ACP session/new response missing sessionId: " + json.dumps(resp)[:200]
            )
        # A failed mode handshake must not leave a reusable execution session.
        await self._apply_session_permission_mode(
            session_id, result.get("modes") if isinstance(result, dict) else None
        )
        self._session_id = session_id
        self._system_prompt_in_session = session_meta is not None
        # Capture the agent's advertised model from session/new's config options, so a
        # turn's usage can name it. Agents that report the model here (e.g. jcode) would
        # otherwise leave it unknown until a later config_option_update, leaving the
        # server unable to attribute per-model token usage for the turn.
        if isinstance(result, dict):
            self._note_config_options(result.get("configOptions"))
            self._note_session_models(result.get("models"))
        self._initial_model = self._active_model
        return self._session_id

    async def _apply_session_permission_mode(self, session_id: str, modes: object) -> None:
        """Move the agent's own session into the mode the permission stance maps to.

        Client-side approvals can implement edit preferences. Planning requires
        the agent itself to enter plan mode before receiving any prompt.

        :param session_id: The session just created.
        :param modes: The ``modes`` value from ``session/new``'s result.
        """
        stance = self._extension.permission_stance
        target = stance.session_modes.get(self._config.permission_mode) if stance else None
        if target is None:
            return
        required = self._config.permission_mode == "plan"
        if isinstance(modes, dict) and modes.get("currentModeId") == target:
            return
        advertised = modes.get("availableModes") if isinstance(modes, dict) else None
        offered = {m.get("id") for m in advertised or [] if isinstance(m, dict)}
        if target not in offered:
            if required:
                raise RuntimeError("ACP plan mode unavailable. No prompt was sent.")
            return
        try:
            response = await self._rpc(
                _AGENT_METHOD_SET_MODE, {"sessionId": session_id, "modeId": target}
            )
        except Exception as exc:
            if required:
                raise RuntimeError("ACP plan mode could not be set. No prompt was sent.") from exc
            logger.warning("acp[%s] %s failed: %s", self._config.name, _AGENT_METHOD_SET_MODE, exc)
            return
        if "error" in response:
            if required:
                raise RuntimeError("ACP plan mode refused. No prompt was sent.")
            logger.warning(
                "acp[%s] %s to %s refused (%s); answering permission requests client-side",
                self._config.name,
                _AGENT_METHOD_SET_MODE,
                target,
                response["error"].get("message", response["error"]),
            )

    def _note_session_models(self, models: object) -> None:
        """Record the model catalog an agent returns from ``session/new``.

        Agents advertise model selection one of two ways: a ``model`` session
        config option (see :meth:`_note_config_options`), or a ``models`` object
        here carrying ``availableModels`` and ``currentModelId``. Agents using the
        latter never emit ``config_option_update``, so without this their model
        stays on the agent's own default and a ``/model`` pick is silently
        dropped — which also leaves the agent billing whatever it defaulted to.

        :param models: The ``models`` value from ``session/new``'s result.
        """
        if not isinstance(models, dict):
            return
        available = models.get("availableModels")
        if isinstance(available, list):
            advertised: list[tuple[str, str]] = []
            for entry in available:
                if isinstance(entry, dict):
                    model_id = entry.get("modelId")
                    if isinstance(model_id, str) and model_id:
                        self._session_model_ids.add(model_id)
                        name = entry.get("name")
                        advertised.append(
                            (model_id, name if isinstance(name, str) and name else model_id)
                        )
            self._advertised_models = advertised
        current = models.get("currentModelId")
        if isinstance(current, str) and current:
            self._active_model = current

    def _session_mcp_servers(self) -> list[_AcpJsonObject]:
        """Build ``session/new.mcpServers`` and snapshot the bridge aliases.

        Relay creation and tool-call classification happen here together so they
        cannot drift apart. No entries means no aliases, so with Omnigent MCP
        disabled every call classifies as agent-native.
        """
        mcp_servers: list[_AcpJsonObject] = []
        if self._config.omnigent_mcp:
            mcp_servers = self._mcp.session_new_servers(
                tools=self._omnigent_tools,
                tool_executor=getattr(self, "_tool_executor", None),
                loop=asyncio.get_event_loop(),
                enabled=True,
            )
        if self._relay_server_name is not None:
            # Every entry is the relay's own.
            mcp_servers = [
                {**entry, "name": self._relay_server_name}
                for entry in mcp_servers
                if isinstance(entry, dict)
            ]
        servers = {str(s.get("name", "")) for s in mcp_servers if isinstance(s, dict)}
        servers.discard("")
        tools = {
            name
            for name in (spec.get("name") for spec in (self._omnigent_tools or []))
            if isinstance(name, str) and name
        }
        # Agents name a bridged tool one of several ways; accept every shape we have
        # seen, plus the bare name for agents that report it unprefixed.
        aliases: dict[str, set[str]] = {}
        for tool in tools if servers else ():
            aliases.setdefault(tool, set()).add(tool)
            for server in servers:
                for alias in (
                    f"mcp_{server}_{tool}",
                    f"mcp__{server}__{tool}",
                    f"{server}__{tool}",
                ):
                    aliases.setdefault(alias, set()).add(tool)
        self._bridge_tool_names = {
            alias: next(iter(names)) for alias, names in aliases.items() if len(names) == 1
        }
        self._bridge_tool_aliases = frozenset(self._bridge_tool_names)
        self._bridge_servers = frozenset(servers)
        self._bridge_tools = frozenset(tools) if servers else frozenset()
        return mcp_servers

    # ------------------------------------------------------------------
    # Server-initiated requests (agent → client)
    # ------------------------------------------------------------------

    async def _respond_to_agent_request(self, request: _AcpJsonObject) -> None:
        """Answer a server-initiated ACP request from the agent.

        - ``session/request_permission`` — decide via Omnigent's TOOL_CALL policy
          + human-consent elicitation (:meth:`_decide_permission`), then select
          the matching allow/reject option. NOT a blind approve.
        - ``fs/read_text_file`` / ``fs/write_text_file`` — when fs delegation is
          advertised, execute through the Omnigent OSEnvironment so the spec's
          sandbox read/write roots are enforced. Off → never arrive.
        - anything else — reply with JSON-RPC ``method not found`` so the agent
          fails loudly rather than acting on empty data.
        """
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params", {}) or {}
        logger.debug("acp[%s] agent request: method=%s id=%s", self._config.name, method, req_id)

        result: _AcpJsonObject | None = None
        error: _AcpJsonObject | None = None
        try:
            if method == _AGENT_REQUEST_REQUEST_PERMISSION:
                allow, option_id = await self._decide_permission(params)
                result = self._permission_outcome(params, allow=allow, option_id=option_id)
            elif method == "fs/read_text_file" and self._fs_delegation:
                result = await self._handle_fs_read(params)
            elif method == "fs/write_text_file" and self._delegates_fs_writes:
                result = await self._handle_fs_write(params)
            else:
                error = {
                    "code": -32601,
                    "message": f"omnigent: unsupported ACP request method {method!r}",
                }
        except _AcpRequestError as exc:
            error = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] agent request %s failed: %s", self._config.name, method, exc)
            error = {"code": -32603, "message": f"{method} failed: {exc}"}

        reply: _AcpJsonObject = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        await self._send(reply)

    # ------------------------------------------------------------------
    # Filesystem delegation (agent → client, when fs capability advertised)
    # ------------------------------------------------------------------

    async def _ensure_os_environment(self) -> OSEnvironment:
        """Lazily create the OSEnvironment backing fs delegation."""
        if self._os_environment is None:
            env = create_os_environment(self._os_env)
            if env is None:
                raise _AcpRequestError(-32603, "omnigent: no os_env for fs delegation")
            self._os_environment = env
        return self._os_environment

    async def _handle_fs_read(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/read_text_file`` by reading through the OSEnvironment.

        ACP params ``{path, line?, limit?}`` (1-based start line, max line count;
        both optional → whole file) map onto :meth:`OSEnvironment.read`.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/read_text_file requires a string 'path'")
        line = params.get("line")
        limit = params.get("limit")
        offset = line if isinstance(line, int) and line >= 1 else 1
        read_limit = limit if isinstance(limit, int) and limit >= 1 else None

        env = await self._ensure_os_environment()
        result = await env.read(path, offset=offset, limit=read_limit)
        if "error" in result:
            message = str(result["error"])
            code = _ACP_RESOURCE_NOT_FOUND_CODE if _looks_like_missing_file(message) else -32603
            raise _AcpRequestError(code, message)
        if result.get("encoding") != "utf-8":
            raise _AcpRequestError(-32603, f"{path}: not a UTF-8 text file")
        return {"content": result.get("content", "")}

    async def _handle_fs_write(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/write_text_file`` by writing through the OSEnvironment.

        ACP params ``{path, content}``; the write goes through the helper so the
        spec's sandbox write roots are enforced at the Python layer.
        """
        path = params.get("path")
        content = params.get("content")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/write_text_file requires a string 'path'")
        if not isinstance(content, str):
            raise _AcpRequestError(-32602, "fs/write_text_file requires string 'content'")

        env = await self._ensure_os_environment()
        result = await env.write(path, content)
        if "error" in result:
            raise _AcpRequestError(-32603, str(result["error"]))
        return {}

    # ------------------------------------------------------------------
    # Permission (session/request_permission) → policy + elicitation
    # ------------------------------------------------------------------

    def _request_args(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Merge cached and request arguments, retaining all established file targets."""
        tool_call = params.get("toolCall") or {}
        call_id = tool_call.get("toolCallId")
        call_id = call_id if isinstance(call_id, str) else None
        raw = tool_call.get("rawInput")
        cached_input = self._tool_inputs.get(call_id) if call_id else None
        if isinstance(raw, dict) and raw:
            if isinstance(cached_input, dict) and cached_input:
                merged = dict(cached_input)
                merged.update(raw)
                cached_paths = cached_input.get("paths")
                raw_paths = raw.get("paths")
                cached_machine = self._tool_machines.get(call_id) if call_id else None
                cached_name = self._tool_identities.get(call_id) if call_id else None
                name, _ = _protocol_identity(
                    tool_call,
                    self._bridge_tool_names,
                    machine=cached_machine,
                    args=merged,
                )
                if (name or cached_name) in {"sys_os_edit", "sys_os_read"}:
                    if isinstance(cached_paths, list) and isinstance(raw_paths, list):
                        # Union the targets; never concatenate them.
                        merged["paths"] = _dedupe_targets([*cached_paths, *raw_paths])
                return merged
            return raw
        if isinstance(cached_input, dict) and cached_input:
            return cached_input
        return raw if isinstance(raw, dict) else {}

    def _extract_tool_call(self, params: _AcpJsonObject) -> tuple[str, _AcpJsonObject] | None:
        """Resolve a request against cached identity and targets; fail closed on ambiguity."""
        tool_call = params.get("toolCall") or {}
        call_id = tool_call.get("toolCallId")
        call_id = call_id if isinstance(call_id, str) else None
        args = self._request_args(params)

        if call_id and call_id in self._tool_unresolvable:
            # Conflicting or unparseable protocol statements exist for this
            # call: no single statement may resolve it.
            return None

        machine_candidates = _machine_tool_candidates(tool_call)
        machine = machine_candidates[0] if machine_candidates else None
        cached_machine = self._tool_machines.get(call_id) if call_id else None
        name, conflicted = _protocol_identity(
            tool_call, self._bridge_tool_names, machine=cached_machine, args=args
        )
        if (
            machine
            and cached_machine
            and self._bridge_tool_names.get(machine, machine)
            != self._bridge_tool_names.get(cached_machine, cached_machine)
        ):
            conflicted = True
        if conflicted:
            if call_id:
                self._tool_unresolvable.add(call_id)
            return None
        request_kind = tool_call.get("kind")
        if isinstance(request_kind, str) and not request_kind:
            # An empty kind is malformed protocol, not an omission: it must
            # not weaken the announced contract by displacing the cached kind.
            if call_id:
                self._tool_unresolvable.add(call_id)
            return None
        cached_name = self._tool_identities.get(call_id) if call_id else None
        cached_kind = self._tool_kinds.get(call_id) if call_id else None
        if isinstance(request_kind, str) and request_kind and name is None and cached_kind is None:
            return None
        if isinstance(request_kind, str) and request_kind and cached_kind is not None:
            if not _compatible_kinds(
                cached_kind, request_kind, cached_name or (name if cached_machine else None)
            ):
                # Incompatible or unmapped kinds cannot replace the cache.
                if call_id:
                    self._tool_unresolvable.add(call_id)
                return None
        if name is not None:
            if (
                cached_name is not None
                and cached_name != name
                and not (
                    cached_name == "sys_os_read"
                    and name in _NATIVE_SEARCH_TOOL_NAMES
                    and cached_machine is None
                )
            ):
                # The request names a different tool than its announcement.
                if call_id:
                    self._tool_unresolvable.add(call_id)
                return None
            resolved = name
        else:
            if cached_name is None:
                return None
            resolved = cached_name
        retained_kind = _retain_kind(cached_kind, request_kind)
        if call_id and retained_kind is not None:
            self._tool_kinds[call_id] = retained_kind
        if resolved in {"sys_os_edit", "sys_os_read"} and call_id in self._pending_targets:
            pending = self._pending_targets[call_id]
            paths = args.get("paths", [])
            if pending is None or not isinstance(paths, list):
                return None
            # Union the targets; never concatenate them.
            args = {**args, "paths": _dedupe_targets([*paths, *pending])}
        # Preserve the stricter cached move contract.
        effective = dict(tool_call)
        if cached_kind == "move" or not isinstance(effective.get("kind"), str):
            effective["kind"] = cached_kind
        identity = _canonicalize_tool_args(resolved, args, effective)
        if identity is None or resolved not in {"sys_os_edit", "sys_os_read"}:
            return identity
        name, normalized = identity
        # Resolve every target against the agent cwd before policy checks.
        root = os.path.realpath(self._cwd)

        def relative(path: str) -> str:
            if "\\" in path:
                return path
            target = os.path.realpath(os.path.join(root, path))
            if os.path.commonpath((root, target)) == root:
                return os.path.relpath(target, root)
            return target

        for key in (*_PATH_LIKE_ARG_KEYS, "source", *_MOVE_DESTINATION_KEYS):
            if isinstance(normalized.get(key), str):
                normalized[key] = relative(normalized[key])
        normalized["paths"] = [relative(path) for path in normalized["paths"]]
        return name, normalized

    def _display_tool_name(self, params: _AcpJsonObject, canonical: str) -> str:
        """A human-facing name for the approval card: the agent's title if it sent one.

        The title is display-only. Policy evaluation always uses the canonical
        identity. The card shows the title beside the call's real arguments, so
        the user still reads what is about to run.
        """
        tool_call = params.get("toolCall") or {}
        title = tool_call.get("title")
        if isinstance(title, str) and title:
            return title
        call_id = tool_call.get("toolCallId")
        call_id = call_id if isinstance(call_id, str) else None
        cached = self._tool_names.get(call_id) if call_id else None
        return cached if cached else canonical

    def _announced(self, tool_call: _AcpJsonObject, key: str) -> str | None:
        """A permission request's ``name`` or ``kind``, from the request or its ``tool_call``."""
        value = tool_call.get(key)
        if isinstance(value, str) and value:
            return value
        call_id = tool_call.get("toolCallId")
        return self._tool_fields.get(call_id, {}).get(key) if isinstance(call_id, str) else None

    def _stance_allows(self, params: _AcpJsonObject) -> bool:
        """Whether the vendor's permission stance answers this request without a card.

        Another server's MCP tool always asks, even when its name or kind reads like a
        read. Omnigent's read-only tools are allowed in every stance mode; its other
        tools ask. Reads are allowed in every mode the stance serves; edits only in its
        auto-edit modes. Called after the TOOL_CALL policy, so a DENY or ASK has won.
        """
        stance: AcpPermissionStance | None = self._extension.permission_stance
        mode = self._config.permission_mode
        if stance is None or mode not in stance.session_modes:
            return False
        identity = self._extract_tool_call(params)
        if identity is None:
            return False
        _, args = identity
        tool_call = params.get("toolCall") or {}
        agent_name = self._announced(tool_call, "name")
        if self._is_foreign_mcp_call(agent_name, args):
            return False
        omnigent_tool = self._omnigent_tool(agent_name, args)
        if omnigent_tool is not None:
            return omnigent_tool in _STANCE_ALLOWED_OMNIGENT_TOOLS
        kind = self._announced(tool_call, "kind")
        if kind in _READ_TOOL_KINDS or (kind is None and agent_name in stance.read_tool_names):
            return True
        return (
            kind == _EDIT_TOOL_KIND
            and mode in stance.auto_edit_modes
            and self._edits_stay_in_workspace(tool_call, args, stance)
        )

    def _edits_stay_in_workspace(
        self, tool_call: _AcpJsonObject, args: _AcpJsonObject, stance: AcpPermissionStance
    ) -> bool:
        """Whether an edit names files, all inside the session's cwd and outside ``.git``.

        Paths come from ACP's ``locations`` and the stance's path arguments, with
        symlinks resolved. An edit naming no file, or any file elsewhere, keeps its card.
        """
        locations = tool_call.get("locations")
        if not isinstance(locations, list):
            call_id = tool_call.get("toolCallId")
            locations = self._tool_locations.get(call_id, []) if isinstance(call_id, str) else []
        paths = [entry.get("path") if isinstance(entry, dict) else None for entry in locations]
        paths += [args[key] for key in stance.edit_path_arguments if key in args]
        workspace = Path(self._cwd or os.getcwd()).resolve()
        return bool(paths) and all(_inside_workspace(path, workspace) for path in paths)

    def _omnigent_tool(self, agent_name: str | None, args: _AcpJsonObject) -> str | None:
        """The relay tool a permission request calls, judged only by names the agent gives.

        Either the agent's generic MCP tool routed to the relay's server, or the agent's
        ``mcp_<server>_<tool>`` name. Arguments, ``_meta`` and titles are model-written,
        so a command naming the relay's tool there is not Omnigent's.
        """
        if agent_name == _GENERIC_MCP_TOOL:
            server, tool = args.get("ServerName"), args.get("ToolName")
            if not (isinstance(server, str) and server in self._bridge_servers):
                return None
            return tool if isinstance(tool, str) and tool in self._bridge_tools else None
        return next(
            (
                tool
                for server in self._bridge_servers
                for tool in self._bridge_tools
                if agent_name == f"mcp_{server}_{tool}"
            ),
            None,
        )

    def _is_foreign_mcp_call(self, agent_name: str | None, args: _AcpJsonObject) -> bool:
        """Whether a request names an MCP server or tool that isn't the Omnigent relay's.

        agy's generic MCP tool names its server in its input, and its own name for an MCP
        tool starts ``mcp_``; either one that isn't a relay tool is another server's.
        """
        server = args.get("ServerName")
        if server is not None and not (isinstance(server, str) and server in self._bridge_servers):
            return True
        names_mcp = (
            server is not None
            or agent_name == _GENERIC_MCP_TOOL
            or (agent_name or "").startswith("mcp_")
        )
        return names_mcp and self._omnigent_tool(agent_name, args) is None

    @property
    def _bypass_permissions(self) -> bool:
        """Whether the user opted out of approval cards for this agent.

        Mirrors :class:`~omnigent.inner.claude_sdk_executor.ClaudeSDKExecutor`'s
        ``can_use_tool`` stance: ``"bypassPermissions"`` and nothing else, so the ``"auto"``
        default keeps prompting. (Cursor also treats ``"auto"`` as no-prompt;
        ACP agents ask only about actions they consider permission-worthy, so
        silencing the default would drop meaningful prompts.)
        """
        return self._config.permission_mode == "bypassPermissions"

    @staticmethod
    def _permission_options(params: _AcpJsonObject) -> list[_AcpJsonObject]:
        """The agent's offered options, each an ``{optionId, name, kind}`` dict."""
        return [o for o in (params.get("options") or []) if isinstance(o, dict)]

    def _scoped_options(self, params: _AcpJsonObject) -> list[tuple[str, _AcpJsonObject]] | None:
        """Label the agent's options for a choice card, or ``None`` if unusable.

        Unusable means: fewer than two options, a blank or duplicated label (the
        reply names the label, so duplicates are ambiguous), or no ``reject_*``
        option — a choice card replaces the Approve/Reject buttons, so without one
        the user would have no way to say no.
        """
        labeled = [(str(o.get("name") or "").strip(), o) for o in self._permission_options(params)]
        if len(labeled) < 2 or any(not name for name, _ in labeled):
            return None
        labels = [name for name, _ in labeled]
        if len(set(labels)) != len(labels):
            return None
        if not any("reject" in str(o.get("kind", "")) for _, o in labeled):
            return None
        return labeled

    async def _ask_user(
        self, tool_name: str, tool_input: _AcpJsonObject, params: _AcpJsonObject
    ) -> tuple[bool, str | None]:
        """Route a permission request to the user; return ``(allowed, option_id)``.

        Prefers the choice bridge, which puts the agent's *own* options on the
        card: picking "allow this command for the session" is one click the agent
        then honors itself, so the same command class stops re-prompting. Falls
        back to the yes/no bridge, whose grant stays once-scoped.
        """
        choice_handler = self._elicitation_choice_handler
        labeled = self._scoped_options(params) if choice_handler is not None else None
        if choice_handler is not None and labeled is not None:
            chosen = await choice_handler(tool_name, tool_input, [name for name, _ in labeled])
            if chosen is None:
                return False, None
            picked = next((o for name, o in labeled if name == chosen), None)
            if picked is None:
                logger.warning(
                    "acp permission choice %r was not offered; denying tool=%s", chosen, tool_name
                )
                return False, None
            option_id = picked.get("optionId")
            allowed = "allow" in str(picked.get("kind", ""))
            logger.info(
                "acp permission %s by user (scope=%s): tool=%s",
                "allowed" if allowed else "denied",
                option_id,
                tool_name,
            )
            return allowed, (option_id if isinstance(option_id, str) else None)

        handler = self._elicitation_handler
        if handler is None:
            return False, None
        return bool(await handler(tool_name, tool_input)), None

    async def _decide_permission(self, params: _AcpJsonObject) -> tuple[bool, str | None]:
        """Decide a permission request — policy then elicitation.

        1. **TOOL_CALL policy** (:attr:`_policy_evaluator`), evaluated against
           the canonical identity derived from the protocol (never the display
           ``title``): a hard ``POLICY_ACTION_DENY`` denies;
           ``POLICY_ACTION_ASK`` defers to elicitation (and **fails closed**
           when no handler is wired); ``ALLOW`` / unspecified falls through.
        2. **Permission stance** (:meth:`_stance_allows`): a vendor's reads, Omnigent's
           read-only tools, and edits under an accept-edits mode are answered without a card.
        3. **Human-consent elicitation**: the agent's own options via
           :attr:`_elicitation_choice_handler`, else a yes/no card via
           :attr:`_elicitation_handler`. Skipped under
           ``permission_mode="bypassPermissions"`` — but only for a request no
           policy had an opinion on, so a DENY still blocks and a policy that
           says ASK still prompts. A call whose identity cannot be established
           never reaches either: it fails closed before evaluation.

        When neither bridge is wired (standalone / unit tests), falls back to
        allow so direct use of the executor isn't blocked. In normal runner
        operation the adapter installs both, so destructive actions are gated.

        :returns: ``(allowed, option_id)`` — *option_id* is the scope the user
            picked from the agent's options, or ``None`` to let
            :meth:`_permission_outcome` choose the narrowest grant.
        """
        identity = self._extract_tool_call(params)
        if identity is None:
            # Without a protocol identity no policy can match the call, so it is
            # denied before evaluation.
            tool_call = params.get("toolCall") or {}
            logger.warning(
                f"acp permission denied: no protocol tool identity "
                f"(title={tool_call.get('title')!r}, kind={tool_call.get('kind')!r}, "
                f"toolCallId={tool_call.get('toolCallId')!r})"
            )
            return False, None
        tool_name, tool_input = identity
        display_name = self._display_tool_name(params, tool_name)
        policy_eval = getattr(self, "_policy_evaluator", None)
        # Either bridge can carry the question to the user.
        can_ask = (
            self._elicitation_handler is not None or self._elicitation_choice_handler is not None
        )

        if policy_eval is not None:
            action: str | None
            try:
                verdict = await policy_eval(
                    "PHASE_TOOL_CALL",
                    {"name": tool_name, "arguments": decode_json_object_arguments(tool_input)},
                )
                action = getattr(verdict, "action", None)
            except Exception as exc:  # noqa: BLE001 — fail open to elicitation
                logger.warning("acp TOOL_CALL policy eval failed for %s: %s", tool_name, exc)
                action = None
            if action == "POLICY_ACTION_DENY":
                logger.info("acp permission denied by policy: tool=%s", tool_name)
                return False, None
            if action == "POLICY_ACTION_ASK":
                if not can_ask:
                    logger.warning(
                        "acp TOOL_CALL policy ASK with no elicitation handler; denying tool=%s",
                        tool_name,
                    )
                    return False, None
                return await self._ask_user(display_name, tool_input, params)
            # ALLOW / UNSPECIFIED / unknown → fall through to elicitation.

        if self._stance_allows(params):
            logger.info(
                "acp permission allowed (%s): tool=%s", self._config.permission_mode, tool_name
            )
            return True, None
        if can_ask and not self._bypass_permissions:
            return await self._ask_user(display_name, tool_input, params)
        if can_ask:
            # bypassPermissions: no policy had an opinion and the user asked not
            # to be prompted. Logged at info so the audit trail still names what
            # ran unreviewed. Answered per-request (never the agent's own bypass
            # option) so every later call stays visible to policy.
            logger.info("acp permission allowed (bypassPermissions): tool=%s", tool_name)
            return True, None

        logger.debug("acp permission allowed (no policy/elicitation wired): tool=%s", tool_name)
        return True, None

    @staticmethod
    def _permission_outcome(
        params: _AcpJsonObject, *, allow: bool, option_id: str | None = None
    ) -> _AcpJsonObject:
        """Map a decision to an ACP permission ``outcome``.

        *option_id* is a scope the user picked from the agent's own options; it is
        echoed only after confirming the agent offered it, so we never send an id
        it doesn't know. Without one: on allow prefer a once-scoped grant
        (``allow_once``) over ``allow_always``, so a blanket "always allow" is
        only ever sent because the user chose it; on deny pick a ``reject_*``
        option, or ``cancelled`` when none is offered. The agent's options carry
        both ``optionId`` and ``kind`` (e.g. ``allow_once``).
        """
        options = AcpExecutor._permission_options(params)
        if option_id is not None and any(o.get("optionId") == option_id for o in options):
            return {"outcome": {"outcome": "selected", "optionId": option_id}}

        def _pick(*kinds: str) -> _AcpJsonObject | None:
            for kind in kinds:
                for opt in options:
                    if opt.get("kind") == kind:
                        return opt
            return None

        if allow:
            chosen = _pick("allow_once", "allow_always") or next(
                (o for o in options if "allow" in str(o.get("kind", ""))), None
            )
        else:
            chosen = _pick("reject_once", "reject_always") or next(
                (o for o in options if "reject" in str(o.get("kind", ""))), None
            )
        if chosen is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": chosen.get("optionId")}}

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    @staticmethod
    def _image_blocks_from_content(content: object) -> list[_AcpJsonObject]:
        """Build ACP ``image`` prompt blocks from a message's ``input_image`` blocks."""
        out: list[_AcpJsonObject] = []
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "input_image":
                continue
            parsed = _parse_image_data_uri(block.get("image_url") or block.get("file_data"))
            if parsed:
                mime, data = parsed
                out.append({"type": "image", "mimeType": mime, "data": data})
        return out

    @staticmethod
    def _text_from_blocks(
        blocks: list[object],
        *,
        emit_image_marker: bool = False,
    ) -> str:
        """Extract prompt text from a Responses-API content-block list.

        ACP's ``session/prompt`` text part is plain text, so each block is folded:
        ``input_text``/``output_text``/``text`` verbatim; ``input_file`` inlined
        (fenced) when the runner resolved it to a text data URI, else a marker;
        ``input_image`` as a marker only when *emit_image_marker* is set.
        """
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("input_text", "output_text", "text"):
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif btype == "input_file":
                name = block.get("filename") or block.get("file_id") or "file"
                inlined = _inline_text_file_data(block.get("file_data"))
                if inlined:
                    parts.append(
                        f"--- attached file: {name} ---\n{inlined}\n--- end of {name} ---"
                    )
                else:
                    parts.append(f"[attached file: {name}]")
            elif btype == "input_image" and emit_image_marker:
                name = block.get("filename") or block.get("file_id")
                parts.append(f"[attached image: {name}]" if name else "[attached image]")
        return "\n".join(parts)

    @classmethod
    def _history_prefix(cls, prior: Sequence[object]) -> str:
        """Serialize prior conversation turns into a text prefix.

        On a *fresh* ACP session (the first turn of a newly spawned/respawned
        process, or after a session reset) the agent holds none of the earlier
        conversation. Since :meth:`run_turn` normally sends only the latest user
        turn, we'd lose everything before the switch. Replaying the transcript as
        a labeled ``role: content`` block restores that context.
        """
        lines = ["Conversation so far:"]
        for msg in prior:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", "user")).replace("_", " ")
            raw = msg.get("content")
            if raw is None:
                content = ""
            elif isinstance(raw, str):
                content = raw
            elif isinstance(raw, list):
                content = cls._text_from_blocks(raw, emit_image_marker=True)
            else:
                content = json.dumps(raw, ensure_ascii=True)
            lines.append(f"{role}: {content}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        return "\n".join(lines)

    def _replayed_history(
        self, prior: Sequence[Message], user_text: str, omnigent_session_id: str | None
    ) -> tuple[list[_AcpJsonObject], str]:
        """Give a fresh session the earlier turns: blocks sent before the prompt, and its text.

        A vendor handoff goes before the new message in its own block: an embedded resource
        when the agent accepts one, else text. A plain transcript prefixes the message text.
        """
        render = self._extension.history_handoff
        if render is None:
            history = self._history_prefix(prior)
            return [], f"{history}\n\nuser: {user_text}" if user_text else history
        tool_names = frozenset(str(tool.get("name")) for tool in self._omnigent_tools)
        handoff = render(prior, tool_names, omnigent_session_id)
        if self._embedded_context_supported:
            return [_handoff_resource(handoff, omnigent_session_id)], user_text
        return [{"type": "text", "text": handoff}], user_text

    # ------------------------------------------------------------------
    # Executor interface
    # ------------------------------------------------------------------

    def replays_tool_history(self) -> bool:
        """Keep tool calls and results in history when the vendor renders a handoff."""
        return self._extension.history_handoff is not None

    def handles_tools_internally(self) -> bool:
        """True — the ACP agent runs its own tool loop.

        The Session must NOT re-execute the ``ToolCallRequest`` /
        ``ToolCallComplete`` events we emit from ``tool_call`` updates; they are
        informational (they render tool cards showing what the agent did).
        """
        return True

    def supports_streaming(self) -> bool:
        return True

    def preserves_empty_initiating_message(self) -> bool:
        """Keep the initiating item identity even when its ACP prompt is empty."""
        return True

    def max_context_tokens(self) -> int | None:
        """Return the agent's reported context-window size, if observed yet."""
        return self._context_window

    @staticmethod
    def _usage_from_result(result: _AcpJsonObject) -> dict[str, Any] | None:
        """Map an agent's final ``result.usage`` to Omnigent's usage keys.

        ACP does not standardize usage, but agents that report it (Goose, Devin,
        jcode) use ``{totalTokens, inputTokens, outputTokens}`` plus optional
        ``cachedReadTokens`` / ``cachedWriteTokens``; Omnigent's ``TurnComplete.usage``
        uses ``{input_tokens, output_tokens, total_tokens, cache_read_input_tokens,
        cache_creation_input_tokens}``. Absent → ``None`` (usage simply isn't shown for
        agents that don't report).

        ``cachedReadTokens`` is kept as its own key rather than folded into
        ``input_tokens``: cache reads are real consumption but billed at a
        fraction of the rate, so collapsing them would overstate cost — in one
        measured turn 10,944 of 15,637 input tokens were cache reads.
        ``cache_read_input_tokens`` is the key the rest of the stack already
        speaks, so it renders without any UI change.
        """
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return None
        out: dict[str, Any] = {}
        for acp_key, omni_key in (
            ("inputTokens", "input_tokens"),
            ("outputTokens", "output_tokens"),
            ("totalTokens", "total_tokens"),
            ("cachedReadTokens", "cache_read_input_tokens"),
            ("cachedWriteTokens", "cache_creation_input_tokens"),
        ):
            value = usage.get(acp_key)
            if isinstance(value, int) and not isinstance(value, bool):
                out[omni_key] = value
        return out or None

    def _usage_with_active_model(self, result: _AcpJsonObject) -> dict[str, Any] | None:
        """Usage from the result, tagged with the active model for cost attribution.

        ACP ``result.usage`` carries token counts but no model id, so the server
        cannot attribute a turn's tokens to a model — leaving its per-model usage
        view (``usage_by_model``) empty and the counts unrendered in the UI. Stamp
        the agent's active model (its ``model`` config option, captured at
        ``session/new``) so the tokens are attributed, mirroring how codex stamps
        ``usage["model"]``. The stamp is skipped when the model is unknown or the
        agent already reported one on the result.

        :param result: The ACP ``session/prompt`` result object.
        :returns: The usage dict (with ``model`` when known), or ``None``.
        """
        usage = self._usage_from_result(result)
        if usage is not None and self._active_model and "model" not in usage:
            usage["model"] = self._active_model
        return usage

    def _is_bridge_tool_call(self, name: str, update: _AcpJsonObject) -> bool:
        """True when this tool call reaches Omnigent through the MCP bridge.

        Candidates are the reported name plus the machine names some agents carry
        beside a humanized title. An unrecognized shape reads as agent-native,
        which may duplicate a card but cannot corrupt dispatch correlation.
        """
        if not self._bridge_tool_aliases:
            return False
        update_name = update.get("name")
        update_name = update_name if isinstance(update_name, str) else ""
        raw = update.get("rawInput")
        raw_tool = str(raw.get("tool", "")) if isinstance(raw, dict) else ""
        # Goose reports the machine name under ``_meta.goose.toolCall.toolName``;
        # older builds used the flatter ``_meta.goose.toolName``. Read both.
        meta = update.get("_meta")
        goose = meta.get("goose") if isinstance(meta, dict) else None
        meta_tool = ""
        if isinstance(goose, dict):
            inner = goose.get("toolCall")
            meta_tool = str(
                (inner.get("toolName", "") if isinstance(inner, dict) else "")
                or goose.get("toolName", "")
            )
        # Antigravity's generic MCP tool names the server and tool in its input.
        routed_tool = ""
        if isinstance(raw, dict):
            server, tool = raw.get("ServerName"), raw.get("ToolName")
            if isinstance(server, str) and isinstance(tool, str) and server and tool:
                routed_tool = f"mcp_{server}_{tool}"
        candidates = {c for c in (name, update_name, raw_tool, meta_tool, routed_tool) if c}
        return not self._bridge_tool_aliases.isdisjoint(candidates)

    def _reset_session_state(self) -> None:
        """Forget state that is only valid for the current ACP session."""
        self._session_id = None
        self._initial_model = None
        self._system_prompt_sent = False
        self._advertised_models = None
        self._system_prompt_in_session = False
        self._tool_names.clear()
        self._tool_inputs.clear()
        self._tool_identities.clear()
        self._tool_kinds.clear()
        self._tool_machines.clear()
        self._tool_unresolvable.clear()
        self._pending_targets.clear()
        self._tool_owners.clear()
        self._tool_owner_collisions.clear()
        self._bridge_tool_aliases = frozenset()
        self._bridge_tool_names.clear()
        self._tool_fields.clear()
        self._tool_locations.clear()
        self._bridge_servers = frozenset()
        self._bridge_tools = frozenset()

    def _cache_tool_announcement(self, update: _AcpJsonObject, owner: str) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        if call_id in self._tool_owners and self._tool_owners[call_id] != owner:
            self._tool_owner_collisions.add(call_id)
            self._tool_unresolvable.add(call_id)
        else:
            self._tool_owners[call_id] = owner
        self._tool_names[call_id] = _tool_name(update) or "tool"
        raw = update.get("rawInput")
        args = raw if isinstance(raw, dict) else {}
        merged = dict(self._tool_inputs.get(call_id) or {})
        previous_paths = merged.get("paths")
        merged.update(args)
        candidates = _machine_tool_candidates(update)
        machine = candidates[0] if candidates else None
        cached_machine = self._tool_machines.get(call_id)
        name, conflicted = _protocol_identity(
            update, self._bridge_tool_names, machine=cached_machine, args=merged
        )
        cached_name = self._tool_identities.get(call_id)
        cached_kind = self._tool_kinds.get(call_id)
        kind = update.get("kind")
        if (
            conflicted
            or kind == ""
            or (
                machine
                and cached_machine
                and self._bridge_tool_names.get(machine, machine)
                != self._bridge_tool_names.get(cached_machine, cached_machine)
            )
            or (
                name is not None
                and cached_name is not None
                and name != cached_name
                and not (
                    cached_name == "sys_os_read"
                    and name in _NATIVE_SEARCH_TOOL_NAMES
                    and cached_machine is None
                )
            )
            or (
                isinstance(kind, str)
                and cached_kind is not None
                and not _compatible_kinds(
                    cached_kind, kind, cached_name or (name if cached_machine else None)
                )
            )
            or (
                isinstance(kind, str)
                and kind
                and name is None
                and cached_name is not None
                and cached_kind is None
            )
        ):
            self._tool_unresolvable.add(call_id)
        else:
            if machine:
                self._tool_machines[call_id] = machine
            if name is not None:
                self._tool_identities[call_id] = name
            retained_kind = _retain_kind(cached_kind, kind)
            if retained_kind is not None:
                self._tool_kinds[call_id] = retained_kind
        effective_name = self._tool_identities.get(call_id)
        if (effective_name is None or effective_name in {"sys_os_edit", "sys_os_read"}) and (
            isinstance(previous_paths, list) and isinstance(merged.get("paths"), list)
        ):
            # An omitted ``paths`` leaves the cache's own list here; concatenating
            # would double it on every repeat.
            merged["paths"] = _dedupe_targets([*previous_paths, *merged["paths"]])

        if effective_name is None or effective_name in {"sys_os_edit", "sys_os_read"}:
            targets = _collect_file_targets(update, args)
            pending = self._pending_targets.get(call_id, [])
            if targets is None or pending is None:
                self._pending_targets[call_id] = None
            else:
                self._pending_targets[call_id] = list(dict.fromkeys([*pending, *targets]))
        if effective_name in {"sys_os_edit", "sys_os_read"}:
            targets = self._pending_targets.get(call_id, [])
            if effective_name == "sys_os_edit":
                self._pending_targets.pop(call_id, None)
            if targets is None and effective_name == "sys_os_edit":
                self._tool_unresolvable.add(call_id)
            elif targets:
                paths = merged.get("paths")
                if paths is not None and not isinstance(paths, list):
                    self._tool_unresolvable.add(call_id)
                else:
                    # dedupe against targets
                    # already stored by earlier announcements of this call.
                    merged["paths"] = _dedupe_targets([*(paths or []), *targets])
        elif effective_name is not None:
            self._pending_targets.pop(call_id, None)
        self._tool_inputs[call_id] = merged

    def _forget_tool_call(self, call_id: str) -> str:
        name = self._tool_names.pop(call_id, "tool")
        self._tool_inputs.pop(call_id, None)
        self._tool_identities.pop(call_id, None)
        self._tool_kinds.pop(call_id, None)
        self._tool_machines.pop(call_id, None)
        self._tool_fields.pop(call_id, None)
        self._tool_locations.pop(call_id, None)
        self._pending_targets.pop(call_id, None)
        if call_id not in self._tool_owner_collisions:
            self._tool_unresolvable.discard(call_id)
            self._tool_owners.pop(call_id, None)
        return name

    def _handle_session_update(self, update: _AcpJsonObject) -> list[ExecutorEvent]:
        """Translate one ``session/update`` payload into ExecutorEvents.

        Records tool identities for parent and child calls. Child completions
        do not emit parent cards; conflicting call owners remain unresolvable.
        """
        update_type = update.get("sessionUpdate", "")
        events: list[ExecutorEvent] = []

        # Cache child calls before routing their events away from the parent.
        sub_events = read_subagent_events(update, self._extension.subagent_sources)
        if update_type == _UPDATE_TOOL_CALL:
            owners = {sub.child_key for sub in sub_events if isinstance(sub, SubAgentActivity)}
            if len(owners) > 1:
                call_id = update.get("toolCallId")
                if isinstance(call_id, str):
                    self._tool_owner_collisions.add(call_id)
                    self._tool_unresolvable.add(call_id)
            self._cache_tool_announcement(update, next(iter(owners)) if owners else "")
        if sub_events:
            call_id = update.get("toolCallId")
            if (
                update_type == _UPDATE_TOOL_CALL_UPDATE
                and isinstance(call_id, str)
                and update.get("status") in (_TOOL_STATUS_COMPLETED, _TOOL_STATUS_FAILED)
            ):
                self._forget_tool_call(call_id)
            for sub in sub_events:
                if isinstance(sub, SubAgentStart):
                    events.append(
                        SubAgentStarted(child_key=sub.child_key, title=sub.title, task=sub.task)
                    )
                elif isinstance(sub, SubAgentActivity):
                    events.append(
                        SubAgentToolCall(
                            child_key=sub.child_key,
                            call_id=sub.call_id,
                            name=sub.name,
                            args=dict(sub.args),
                        )
                    )
                else:  # SubAgentEnd
                    events.append(
                        SubAgentCompleted(child_key=sub.child_key, ok=sub.ok, summary=sub.summary)
                    )
            return events

        if update_type == _UPDATE_AGENT_MESSAGE_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(TextChunk(text=text))
        elif update_type == _UPDATE_AGENT_THOUGHT_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(ReasoningChunk(delta=text, event_type="reasoning_text"))
        elif update_type == _UPDATE_TOOL_CALL:
            call_id = update.get("toolCallId")
            name = _tool_name(update) or "tool"
            raw_input = update.get("rawInput")
            args = raw_input if isinstance(raw_input, dict) else {}
            if isinstance(call_id, str) and call_id:
                self._tool_fields[call_id] = {
                    key: value
                    for key in ("name", "kind")
                    if isinstance(value := update.get(key), str) and value
                }
                locations = update.get("locations")
                if isinstance(locations, list):
                    self._tool_locations[call_id] = locations
                metadata: _AcpJsonObject = {"call_id": call_id}
                if not self._is_bridge_tool_call(str(name), update):
                    metadata["internally_executed"] = True
                events.append(ToolCallRequest(name=str(name), args=args, metadata=metadata))
        elif update_type == _UPDATE_TOOL_CALL_UPDATE:
            call_id = update.get("toolCallId")
            status = update.get("status")
            if isinstance(call_id, str) and status in (
                _TOOL_STATUS_COMPLETED,
                _TOOL_STATUS_FAILED,
            ):
                child_call = bool(self._tool_owners.get(call_id))
                name = self._forget_tool_call(call_id)
                if child_call:
                    return events
                events.append(
                    ToolCallComplete(
                        name=name,
                        status=(
                            ToolCallStatus.SUCCESS
                            if status == _TOOL_STATUS_COMPLETED
                            else ToolCallStatus.ERROR
                        ),
                        result=update.get("content") or update.get("rawOutput"),
                        metadata={"call_id": call_id},
                    )
                )
        elif update_type == _UPDATE_USAGE:
            size = update.get("size")
            if isinstance(size, int) and size > 0:
                self._context_window = size

        elif update_type == _UPDATE_CONFIG_OPTION:
            self._note_config_options(update.get("configOptions"))

        return events

    def _note_config_options(self, options: object) -> str | None:
        """Record which session config options the agent exposes, and their values.

        ACP agents advertise settable options (``mode``, ``model``, …) via
        ``config_option_update``. Tracking the ids tells us whether a warm model
        switch is possible at all; tracking ``model``'s ``currentValue`` is the
        only trustworthy record of which model is live — an agent's own
        self-report is unreliable.

        :returns: The echoed ``model`` ``currentValue`` when the payload carried a
            model option, else ``None`` — lets a caller distinguish "the agent
            reported its model" from "no model option present".
        """
        if not isinstance(options, list):
            return None
        model_option: _AcpJsonObject | None = None
        for opt in options:
            if not isinstance(opt, dict):
                continue
            opt_id = opt.get("id")
            if not isinstance(opt_id, str):
                continue
            self._config_option_ids.add(opt_id)
            # An option literally named ``model`` wins; otherwise the first one
            # in the model category, so several matches resolve deterministically.
            if opt_id == _CONFIG_OPTION_MODEL or (
                model_option is None and opt.get("category") == _CONFIG_OPTION_MODEL
            ):
                model_option = opt
        if model_option is None:
            return None
        self._model_config_option_id = model_option["id"]
        if not self._session_model_ids and isinstance(model_option.get("options"), list):
            self._advertised_models = _select_option_values(model_option["options"])
        current = model_option.get("currentValue")
        if not isinstance(current, str) or not current:
            return None
        # An agent that also lists a model catalog names its live model there.
        if not self._session_model_ids:
            self._active_model = current
        return current

    def _rejected_model_fails_turn(self) -> bool:
        """Whether a rejected model selection fails the turn, not the current model."""
        return bool(self._config.available_models) or self._extension.strict_model_selection

    async def _apply_model_override(self, session_id: str, model: str | None) -> None:
        """Warm-switch the agent's model via ACP ``session/set_config_option``.

        Standard ACP (not a vendor extension), so this works for any agent that
        exposes a ``model`` session config option. The transcript is preserved —
        the session is not recreated — so a ``/model`` pick mid-conversation keeps
        the history the agent has already built up.

        Curated sessions fail the turn if the requested model cannot be selected.
        Uncurated sessions retain the fallback to the current model and disable
        unsupported switching for this process.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id, or ``None`` to restore the configured default.
        """
        model = model or self._default_model()
        if not model:
            return
        available = getattr(self._config, "available_models", ())
        if available and model not in available:
            raise _AcpModelSwitchError(
                f"Model {model!r} is not in this ACP agent's configured model list."
            )
        if model == self._active_model:
            return
        if not self._model_switch_supported:
            if available:
                raise _AcpModelSwitchError(f"ACP agent cannot switch to model {model!r}.")
            return
        # An agent that returned a model catalog from ``session/new`` selects
        # models with ``session/set_model`` and never advertises a ``model``
        # config option, so the config-option path below would bail out and leave
        # it on its own default. Take the catalog route first when we have one.
        if self._session_model_ids:
            await self._set_model_via_catalog(session_id, model)
            return
        # Before the first config update, the RPC response determines support.
        if self._config_option_ids and self._model_config_option_id is None:
            if self._rejected_model_fails_turn():
                raise _AcpModelSwitchError(
                    f"ACP agent exposes no model option for switching to {model!r}."
                )
            self._model_switch_supported = False
            logger.info(
                "acp[%s] agent exposes no %r config option; leaving model as-is",
                self._config.name,
                _CONFIG_OPTION_MODEL,
            )
            return

        response = await self._rpc(
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {
                "sessionId": session_id,
                "configId": self._model_config_option_id or _CONFIG_OPTION_MODEL,
                "value": model,
            },
        )
        if "error" in response:
            if self._rejected_model_fails_turn():
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] model switch to %s rejected (%s); continuing on the current model",
                self._config.name,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        # The agent echoes its options back; trust the echoed ``currentValue``
        # over our request, since an agent may normalize or silently reject the
        # id. Fall back to the requested model only when the agent echoed no model
        # option at all (some accept the switch without echoing options) — never
        # overwrite an echoed value with the request, or a later turn would skip a
        # switch it should retry.
        result = response.get("result")
        echoed_model = (
            self._note_config_options(result.get("configOptions"))
            if isinstance(result, dict)
            else None
        )
        if echoed_model is None:
            self._active_model = model
        elif self._rejected_model_fails_turn() and echoed_model != model:
            raise _AcpModelSwitchError(
                f"ACP agent selected {echoed_model!r} instead of requested model {model!r}."
            )
        logger.info(
            "acp[%s] model set to %s (transcript kept)", self._config.name, self._active_model
        )

    def _default_model(self) -> str | None:
        """The model a turn without a pick runs on.

        A launch override must not replace the default restored by later turns:
        ``default_model`` wins, an empty one means the agent's starting model,
        and unset falls back to the launch model, else the agent's starting model.
        """
        default_model = self._config.default_model
        if default_model is None:
            return self._config.model or self._initial_model
        return default_model or self._initial_model

    def _model_options(self) -> list[dict[str, object]]:
        """The agent's advertised models as picker rows, marking the reset target."""
        default_model = self._default_model()
        return [
            {"id": model_id, "displayName": name, "isDefault": model_id == default_model}
            for model_id, name in self._advertised_models or []
        ]

    async def _set_model_via_catalog(self, session_id: str, model: str) -> None:
        """Warm-switch the model with ``session/set_model``.

        Used for agents that advertise a catalog in ``session/new`` rather than a
        ``model`` config option. Like the config-option path this preserves the
        transcript. A rejection fails curated turns; uncurated sessions retain
        their current model and disable further switch attempts.

        The requested id is *not* checked against ``availableModels``: that list
        is what the agent offers interactively, and an id outside it can still be
        valid — Cline accepts its subscription-scoped ``cline-pass/*`` ids, which
        it does not enumerate. An unusable id comes back as an RPC error, which
        is the authoritative answer.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id.
        """
        response = await self._rpc(
            _AGENT_METHOD_SET_MODEL, {"sessionId": session_id, "modelId": model}
        )
        if "error" in response:
            if self._rejected_model_fails_turn():
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] %s to %s rejected (%s); continuing on the current model",
                self._config.name,
                _AGENT_METHOD_SET_MODEL,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        self._active_model = model
        logger.info(
            "acp[%s] model set to %s via %s (transcript kept)",
            self._config.name,
            model,
            _AGENT_METHOD_SET_MODEL,
        )

    async def _drain_stale_queue(self) -> None:
        """Drain items queued before the next prompt without losing what they carry.

        Leftover agent requests are answered; a queued ``config_option_update``
        (agents often report their model right after ``session/new``) is noted
        rather than lost, so the model it names and its option id are current.
        """
        while not self._queue.empty():
            try:
                stale = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not isinstance(stale, dict):
                continue
            if stale.get("method") == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                params = stale.get("params")
                update = params.get("update") if isinstance(params, dict) else None
                if (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == _UPDATE_CONFIG_OPTION
                ):
                    self._note_config_options(update.get("configOptions"))
            elif stale.get("id") is not None and stale.get("method"):
                await self._respond_to_agent_request(stale)

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run one turn of the agent loop via ACP.

        Sends ``session/prompt`` and yields streaming events (text, reasoning,
        tool-call cards) as the agent works, answering any
        ``session/request_permission`` mid-turn, until the final response
        (``stopReason``) arrives — then yields ``TurnComplete`` with usage.

        Every prompt carries ``_meta["ai.omnigent/inputItemId"]``: the persisted
        user item delivered by this turn, or null for synthetic/tool recovery.

        ``tools`` (Omnigent's builtin tool schemas) are captured for the Omnigent
        MCP relay set up at ``session/new`` — the agent still runs its OWN tools.
        When ``omnigent_mcp`` is ``False`` the relay is disabled, so the schemas
        serve no purpose and are discarded immediately rather than stored.
        """
        # Only keep builtin tools when the relay is enabled — they exist solely
        # to back the MCP relay. Storing them when the relay is disabled would
        # let stale data accidentally reach the session/prompt path (#4917).
        self._omnigent_tools = (tools or []) if self._config.omnigent_mcp else []
        try:
            if self._proc is None or self._proc.returncode is not None:
                await self._start_process()
            await self._ensure_initialized()
            self._session_new_system_prompt = system_prompt
            session_id = await self._ensure_session()
        except (HarnessSandboxPreparationError, HarnessSandboxValidationError):
            raise
        except Exception as exc:  # noqa: BLE001
            yield ExecutorError(message=self._startup_error_message(exc), retryable=False)
            return

        # Apply a ``/model`` pick to the live session before prompting, so the
        # switch takes effect on this turn with the transcript intact. Drain first:
        # a report queued behind ``session/new`` names the option id to target.
        requested_model = config.model if config is not None else None
        await self._drain_stale_queue()
        if not self._system_prompt_sent:
            # The agent may report its live model just after session/new.
            self._initial_model = self._active_model
        try:
            await self._apply_model_override(session_id, requested_model)
        except Exception as exc:  # noqa: BLE001
            if self._rejected_model_fails_turn():
                if not isinstance(exc, _AcpModelSwitchError):
                    # A transport failure leaves the actual selection uncertain.
                    self._active_model = None
                yield ExecutorError(
                    message=f"ACP model selection failed: {describe_exception(exc)}. "
                    "No prompt was sent; retry or select another configured model.",
                    retryable=True,
                    preserve_session=(
                        isinstance(exc, (_AcpModelSwitchError, TimeoutError))
                        and self._proc is not None
                        and self._proc.returncode is None
                        and self._reader_task is not None
                        and not self._reader_task.done()
                    ),
                )
                return
            self._model_switch_supported = False
            logger.warning("acp[%s] model switch failed: %s", self._config.name, exc)

        # A fresh ACP session holds no prior context. Captured before the latch
        # flips so we know whether to replay history into this turn.
        fresh_session = not self._system_prompt_sent

        user_text = ""
        image_blocks: list[_AcpJsonObject] = []
        latest_user_idx: int | None = None
        candidate_id = messages[-1].get("input_item_id") if messages else None
        input_item_id = candidate_id if isinstance(candidate_id, str) else None
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            role = msg.get("role", "") if isinstance(msg, dict) else ""
            if role == "user":
                latest_user_idx = idx
                content = msg.get("content", "") if isinstance(msg, dict) else ""
                user_text, image_blocks = self._user_content_to_prompt(content)
                break

        # On a fresh session, replay prior conversation so a subprocess restart
        # (after the agent process exits) or a session reset doesn't drop the
        # thread. A ``/model`` switch no longer respawns — it reconfigures the
        # live session (see ``_apply_model_override``) — so it never reaches here.
        context_blocks: list[_AcpJsonObject] = []
        if fresh_session and latest_user_idx is not None and latest_user_idx > 0:
            context_blocks, user_text = self._replayed_history(
                messages[:latest_user_idx],
                user_text,
                config.session_id if config is not None else None,
            )

        # ACP has no system-prompt field. When inject_system_prompt is enabled
        # (the default), fold the Omnigent system prompt into the first turn so
        # the agent's model sees the spec instructions. When disabled (e.g. for
        # Pi forks like omp that fully own their own system prompt), skip the
        # injection to avoid prepending text that confuses the agent's internal
        # Claude model into emitting XML tool-call fragments (#4917).
        if fresh_session:
            if (
                system_prompt
                and self._config.inject_system_prompt
                and not self._system_prompt_in_session
            ):
                if context_blocks:
                    # Instructions lead, as when the history is prompt text.
                    context_blocks.insert(0, {"type": "text", "text": system_prompt})
                else:
                    user_text = f"{system_prompt}\n\n{user_text}" if user_text else system_prompt
            self._system_prompt_sent = True

        # Drain stale items from a prior turn, plus anything the switch above queued.
        await self._drain_stale_queue()

        loop = asyncio.get_event_loop()
        turns: dict[int, _PromptTurn] = {}
        first = self._start_prompt(
            turns, [*context_blocks, *self._prompt_blocks(user_text, image_blocks)], input_item_id
        )
        self._active_prompt_request_id = first.request_id
        self._cancel_grace_deadline = None
        await self._send_prompt(session_id, first)
        # Steers are accepted only once the first prompt is on the wire, so they follow it.
        queue_get: asyncio.Task[_AcpJsonObject] | None = None
        error_probe = ""

        def close_turn() -> None:
            """Refuse further steers and drop the queue wait, before the turn's last event."""
            nonlocal queue_get
            if queue_get is not None:
                queue_get.cancel()
                queue_get = None
            if self._turn_prompts is turns:
                self._turn_prompts = None

        self._turn_prompts = turns
        try:
            deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS
            accumulated_text: list[str] = []
            turn_error: str | None = None

            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    close_turn()
                    yield ExecutorError(message="Timeout waiting for ACP response", retryable=True)
                    return

                reader = self._reader_task
                if reader is not None and reader.done():
                    # The agent's stdout closed: nothing will answer what is still outstanding.
                    for turn in turns.values():
                        if not turn.future.done():
                            turn.future.set_exception(EOFError("ACP subprocess closed stdout"))

                # Complete only once every prompt of this turn has answered and the queue is
                # drained, so trailing chunks aren't truncated. A steer may answer before the
                # first prompt's updates have finished streaming.
                if all(turn.future.done() for turn in turns.values()) and self._queue.empty():
                    responses: list[_AcpJsonObject] = []
                    for turn in turns.values():
                        try:
                            responses.append(turn.future.result())
                        except Exception as exc:
                            logger.exception("ACP process response retrieval failed")
                            close_turn()
                            self._reset_session_state()
                            yield ExecutorError(
                                message=f"ACP process error: {exc}", retryable=True
                            )
                            return
                    refused = [
                        turn
                        for turn in turns.values()
                        if turn.steered and _answered_with_error(turn.future)
                    ]
                    cancelled = self._cancel_grace_deadline is not None or any(
                        isinstance(result := response.get("result"), dict)
                        and result.get("stopReason") == "cancelled"
                        for response in responses
                    )
                    if refused and not cancelled:
                        # A refused steer runs as a normal prompt in this same turn, not lost.
                        for turn in refused:
                            del turns[turn.request_id]
                        for turn in refused:
                            if self._cancel_grace_deadline is not None:
                                close_turn()
                                yield ExecutorError(
                                    message="ACP turn interrupted", retryable=False
                                )
                                return
                            resent = self._start_prompt(turns, turn.blocks, turn.input_item_id)
                            try:
                                await self._send_prompt(session_id, resent)
                            except Exception as exc:  # noqa: BLE001
                                logger.warning("acp[%s] resend failed: %s", self._config.name, exc)
                                close_turn()
                                yield ExecutorError(
                                    message=f"ACP prompt could not be sent: {exc}", retryable=True
                                )
                                return
                        continue
                    failed = next(
                        (response for response in responses if "error" in response), None
                    )
                    if failed is not None:
                        close_turn()
                        error_msg = failed["error"].get("message", "Unknown ACP error")
                        if "Session not found" in error_msg:
                            self._reset_session_state()
                        yield ExecutorError(message=error_msg, retryable=True)
                        return
                    if turn_error is not None:
                        close_turn()
                        yield ExecutorError(message=turn_error, retryable=True)
                        return
                    result = responses[-1].get("result", {})
                    usage = (
                        self._usage_with_active_model(result) if isinstance(result, dict) else None
                    )
                    close_turn()
                    # In-process every turn; the runner posts only a list the server lacks.
                    if self._advertised_models is not None:
                        yield ModelOptionsReported(models=self._model_options())
                    yield TurnComplete(response="".join(accumulated_text), usage=usage)
                    return

                # Wake on the next notification, any outstanding answer, or the agent's exit,
                # so the turn ends as soon as its last prompt answers. The get task is kept
                # across wake-ups.
                if queue_get is None:
                    queue_get = asyncio.ensure_future(self._queue.get())
                waits: set[asyncio.Future[_AcpJsonObject] | asyncio.Future[None]] = {queue_get}
                waits.update(turn.future for turn in turns.values() if not turn.future.done())
                if reader is not None and not reader.done():
                    waits.add(reader)
                await asyncio.wait(
                    waits,
                    timeout=min(remaining, 2.0),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not queue_get.done():
                    continue
                notification = queue_get.result()
                queue_get = None

                method = notification.get("method", "")
                params = notification.get("params", {})

                if _PROMPT_ANSWERED_KEY in notification:
                    # A steered prompt's reply starts a new segment.
                    error_probe = ""
                elif method == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                    update = params.get("update", {})
                    for event in self._handle_session_update(update):
                        if isinstance(event, (ToolCallRequest, ToolCallComplete)):
                            error_probe = ""
                        if isinstance(event, TextChunk):
                            # Classify each segment's opening text only: an error line can
                            # span chunks, and a ⚠ line later in a segment is ordinary text.
                            if turn_error is None and len(error_probe) < _TURN_ERROR_PROBE_CHARS:
                                error_probe += event.text
                                turn_error = self._turn_error_text(error_probe)
                                if turn_error is not None:
                                    continue
                            accumulated_text.append(event.text)
                        yield event
                elif notification.get("id") is not None and notification.get("method"):
                    # Server-initiated request (session/request_permission / fs/*):
                    # routes through policy + elicitation. Blocks while the human decides.
                    await self._respond_to_agent_request(notification)

                # Inbound message = progress; reset the idle deadline.
                deadline = loop.time() + _PROMPT_TIMEOUT_SECONDS
        finally:
            close_turn()

    def _turn_error_text(self, text: str) -> str | None:
        """The error an extension reads from a message chunk, if the agent wrote one."""
        classify = self._extension.turn_error_text
        return classify(text) if classify is not None else None

    def _user_content_to_prompt(self, content: object) -> tuple[str, list[_AcpJsonObject]]:
        """Split one user message into its prompt text and its image blocks."""
        if isinstance(content, str):
            return content, []
        if isinstance(content, list):
            image_blocks = (
                self._image_blocks_from_content(content) if self._image_supported else []
            )
            text = self._text_from_blocks(content, emit_image_marker=not self._image_supported)
            return text, image_blocks
        return "", []

    @staticmethod
    def _prompt_blocks(user_text: str, image_blocks: list[_AcpJsonObject]) -> list[_AcpJsonObject]:
        """The ``session/prompt`` content blocks for one user message."""
        blocks: list[_AcpJsonObject] = []
        if user_text or not image_blocks:
            blocks.append({"type": "text", "text": user_text})
        blocks.extend(image_blocks)
        return blocks

    def _start_prompt(
        self,
        turns: dict[int, _PromptTurn],
        blocks: list[_AcpJsonObject],
        input_item_id: str | None,
        *,
        steered: bool = False,
    ) -> _PromptTurn:
        """Allocate a ``session/prompt`` id and its answer future for the open turn."""
        self._rpc_id += 1
        request_id = self._rpc_id
        future: asyncio.Future[_AcpJsonObject] = asyncio.get_event_loop().create_future()
        self._pending[request_id] = future
        turn = _PromptTurn(request_id, future, blocks, input_item_id, steered)
        turns[request_id] = turn
        return turn

    async def _send_prompt(self, session_id: str, turn: _PromptTurn) -> None:
        """Write one ``session/prompt`` request for *turn*."""
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": turn.request_id,
                "method": _AGENT_METHOD_SESSION_PROMPT,
                "params": {
                    "sessionId": session_id,
                    "prompt": turn.blocks,
                    "_meta": {_META_INPUT_ITEM_ID: turn.input_item_id},
                },
            }
        )

    def supports_live_message_queue(self) -> bool:
        """Whether a mid-turn message can steer the running turn.

        True only once an initialize result from an agent that steers (agy 1.5+) is in
        hand and its process is alive. Before that, a mid-turn message waits for the next turn.
        """
        proc = self._proc
        reader = self._reader_task
        return (
            self._steering_supported
            and proc is not None
            and proc.returncode is None
            and reader is not None
            and not reader.done()
        )

    async def enqueue_session_message(
        self,
        session_key: str,  # noqa: ARG002 — one ACP session per process
        content: EnqueuedContent,
    ) -> bool:
        """Steer the running turn by sending *content* as another ``session/prompt``.

        The steer's updates stream into the turn that is already open, and the turn ends
        only after every prompt it sent has answered.

        :returns: ``False`` when no turn is open or the agent cannot steer, so the runtime
            keeps the message for its next turn.
        """
        turns = self._turn_prompts
        session_id = self._session_id
        if (
            turns is None
            or session_id is None
            or self._cancel_grace_deadline is not None
            or not self.supports_live_message_queue()
        ):
            return False
        user_text, image_blocks = self._user_content_to_prompt(content)
        steer = self._start_prompt(
            turns, self._prompt_blocks(user_text, image_blocks), None, steered=True
        )
        try:
            await self._send_prompt(session_id, steer)
        except asyncio.CancelledError:
            # Withdraw the steer, then keep the cancellation: the write may have landed, and
            # swallowing the cancel would leave the adapter's watcher waiting for work forever.
            self._withdraw_steer(turns, steer)
            raise
        except Exception as exc:  # noqa: BLE001
            # Treat a failed write as not sent, so the runtime keeps the message for its next turn.
            self._withdraw_steer(turns, steer)
            logger.warning("acp[%s] steer not sent: %s", self._config.name, exc)
            return False
        return True

    def _withdraw_steer(self, turns: dict[int, _PromptTurn], steer: _PromptTurn) -> None:
        """Forget a steer the turn must not wait on."""
        turns.pop(steer.request_id, None)
        self._pending.pop(steer.request_id, None)

    async def interrupt_session(self, session_key: str) -> bool:  # noqa: ARG002 — one ACP session per process
        """Abort the running turn via the ACP ``session/cancel`` notification.

        The agent responds by ending the in-flight ``session/prompt`` with a
        ``cancelled`` stop reason, which the ``run_turn`` loop then surfaces.
        Best-effort: a no-op (returns ``False``) if there's no live session.
        """
        if self._proc is None or self._proc.returncode is not None or self._session_id is None:
            return False
        # Stop accepting or replaying steers before the cancel write can yield.
        if self._cancel_grace_deadline is None:
            self._cancel_grace_deadline = (
                asyncio.get_running_loop().time() + ACP_CANCEL_GRACE_SECONDS
            )
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "method": _CLIENT_NOTIFICATION_SESSION_CANCEL,
                    "params": {"sessionId": self._session_id},
                }
            )
            return True
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.debug("acp[%s] session/cancel failed: %s", self._config.name, exc)
            return False

    async def close_session(self, session_key: str) -> None:
        """Close a named session (no-op; the ACP session is per-process)."""

    def close_timeout(self) -> float:
        return ACP_REAP_TIMEOUT_SECONDS

    async def close(self) -> None:
        """Allow a cancelled prompt to answer, then terminate the agent subprocess."""
        if self._cancel_grace_deadline is not None:
            # Every prompt of the open turn, a steer included, must answer its cancel.
            answers = [turn.future for turn in (self._turn_prompts or {}).values()]
            if self._active_prompt_request_id is not None:
                active = self._pending.get(self._active_prompt_request_id)
                if active is not None:
                    answers.append(active)
            undone = [answer for answer in answers if not answer.done()]
            remaining = self._cancel_grace_deadline - asyncio.get_running_loop().time()
            # Keep the reader and stdin alive while the cancelled prompts answer.
            if undone and remaining > 0:
                await asyncio.wait(undone, timeout=remaining)
            if any(not answer.done() for answer in undone):
                logger.debug(
                    "acp[%s] cancelled session/prompt did not answer within the grace period",
                    self._config.name,
                )
        self._cancel_grace_deadline = None
        self._active_prompt_request_id = None
        self._reset_session_state()
        # Tear down the Omnigent MCP relay HTTP server + its bridge dir first.
        with contextlib.suppress(Exception):
            self._mcp.close()
        if self._reader_task:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        if self._stderr_task:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None
        if self._os_environment is not None:
            with contextlib.suppress(Exception):
                self._os_environment.close()
            self._os_environment = None
        if self._proc:
            with contextlib.suppress(Exception):
                self._proc.stdin.close()  # type: ignore[union-attr]
            try:
                # Tree-aware: the handle is the sandbox launcher, not the
                # agent it forked. A bare terminate() orphans the agent.
                _proc.terminate_tree(self._proc)
                await asyncio.wait_for(self._proc.wait(), timeout=_ACP_TERMINATION_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    _proc.kill_tree(self._proc)
            finally:
                self._proc = None
