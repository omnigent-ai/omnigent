"""Built-in safety policies for common guardrails.

Provides ready-to-use policy callables that admins and users
can attach to sessions via the CRUD API without writing custom
Python. Each callable follows the :class:`PolicyEvent` →
:class:`PolicyResponse` contract.
"""

from __future__ import annotations

import hashlib as _hashlib
import json as _json
import logging as _logging
import re as _re
from collections.abc import Callable
from typing import Any, Literal

from omnigent.entities.scheduled_task import (
    DEFAULT_AUTOMATION_PROJECT_NAME,
    ScheduledTask,
    create_uses_default_automation_project,
)
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.native.permission_modes import (
    AGENT_DEFAULT_PERMISSION_MODE_HINT,
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.native.unprompted_tools import POLICY_REVIEWED_AUTOMATION_TOOLS
from omnigent.policies.schema import (
    PolicyCallable,
    PolicyEvent,
    PolicyResponse,
    request_attachments,
    request_user_text,
)

_ALLOW: PolicyResponse = {"result": "ALLOW"}

_SYS_OS_TOOLS = frozenset(
    {"sys_os_read", "sys_os_write", "sys_os_edit", "sys_os_shell", "sys_watch_set"}
)

# Omnigent terminal tools that run, read, or stop a terminal process.
# ``sys_terminal_launch`` starts a configured command and ``sys_terminal_send``
# types into it, so either runs commands the way ``sys_os_shell`` does;
# ``sys_terminal_read`` returns pane output, including the user's own shells
# in the session, and ``sys_terminal_close`` kills the process.
# ``sys_terminal_list`` only names terminals, so it is not gated.
_SYS_TERMINAL_TOOLS = frozenset(
    {"sys_terminal_launch", "sys_terminal_send", "sys_terminal_read", "sys_terminal_close"}
)

# Claude Code / Codex native tools that MUTATE a file, surfaced via the
# PreToolUse hook contract. Single source of truth: the write policies in
# ``omnigent.policies.builtins.orchestration`` build their gated sets from
# this, and it must stay equal to ``_CLAUDE_NATIVE_EDIT_TOOLS`` in
# ``omnigent.server.routes._sessions.common`` (asserted in the tests).
NATIVE_WRITE_TOOLS: frozenset[str] = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

# Codex's file-edit tool, surfaced to the PreToolUse hook (codex-native) and as an
# observed ``fileChange`` (in-process codex) under the name ``apply_patch``. Kept
# apart from ``NATIVE_WRITE_TOOLS``, which mirrors the claude-native edit tools.
CODEX_NATIVE_WRITE_TOOLS: frozenset[str] = frozenset({"apply_patch"})

# The file write goose and qwen delegate to Omnigent over ACP (``fs/write_text_file``),
# carrying a ``path`` argument.
ACP_FS_WRITE_TOOLS: frozenset[str] = frozenset({"write_text_file"})

# The file read goose and qwen delegate to Omnigent over ACP (``fs/read_text_file``).
ACP_FS_READ_TOOLS: frozenset[str] = frozenset({"read_text_file"})

# Claude Code and Codex native tool names surfaced via the PreToolUse /
# PostToolUse hook contract (see ``omnigent.native.native_policy_hook``).
# These bypass Omnigent' ``sys_os_*`` MCP tools and execute directly
# inside the CLI subprocess.
_NATIVE_OS_TOOLS = NATIVE_WRITE_TOOLS | CODEX_NATIVE_WRITE_TOOLS | {"Bash", "Read", "Glob", "Grep"}

_APPLY_PATCH_ADD = "*** Add File: "
_APPLY_PATCH_UPDATE = "*** Update File: "
_APPLY_PATCH_TARGET_PREFIXES = (
    _APPLY_PATCH_ADD,
    _APPLY_PATCH_UPDATE,
    "*** Delete File: ",
    "*** Move to: ",
)


def _patch_text_targets(text: str) -> list[str]:
    """
    Read the file headers out of ``apply_patch`` text the way Codex's parser does.

    A header line is matched after stripping, so an indented header still counts.
    Inside a hunk body it is not a header: an Update hunk's lines starting with a
    space, ``+`` or ``-`` and an Add hunk's ``+`` lines are file content, so a
    context line such as `` *** Update File: /etc/hosts`` names no target.

    :param text: The patch text, e.g. ``"*** Begin Patch\n*** Add File: a.py\n+x\n"``.
    :returns: The target paths in order of appearance.
    """
    targets: list[str] = []
    body_markers = ""
    after_update_header = False
    # Split on "\n" only, as Codex does: str.splitlines() also breaks on Unicode
    # separators, which would surface a header Codex reads as content, or hide one.
    for line in text.split("\n"):
        # The line right after an Update header may name its move destination;
        # read it even when indented, so no reading of the line misses one.
        move_line = after_update_header and line.strip().startswith("*** Move to: ")
        after_update_header = False
        if body_markers and line[:1] and line[:1] in body_markers and not move_line:
            continue
        stripped = line.strip()
        for prefix in _APPLY_PATCH_TARGET_PREFIXES:
            if stripped.startswith(prefix) and stripped[len(prefix) :].strip():
                targets.append(stripped[len(prefix) :].strip())
                if prefix == _APPLY_PATCH_ADD:
                    body_markers = "+"
                elif prefix == _APPLY_PATCH_UPDATE:
                    body_markers = " +-"
                    after_update_header = True
                elif prefix != "*** Move to: ":
                    body_markers = ""
                break
    return targets


def apply_patch_targets(args: object) -> list[str]:
    """
    Return every file an ``apply_patch`` call writes, creates, deletes or moves to.

    Codex passes the patch text itself (its freeform tool input), the text under
    ``command`` / ``patch`` / ``input``, or a structured ``changes`` list (or
    ``{path: change}`` map) whose entries carry ``path`` and, for a move,
    ``move_path`` / ``movePath`` on the entry, its ``kind``, or an externally
    tagged variant such as ``{"update": {"move_path": ...}}``.

    :param args: The tool call's ``arguments``.
    :returns: The target paths in order of appearance; empty when none can be read.
    """
    if isinstance(args, str):
        return _patch_text_targets(args)
    if not isinstance(args, dict):
        return []
    targets: list[str] = []
    for key in ("command", "patch", "input"):
        text = args.get(key)
        if isinstance(text, list):
            text = "\n".join(part for part in text if isinstance(part, str))
        if isinstance(text, str):
            targets.extend(_patch_text_targets(text))
    changes = args.get("changes")
    if isinstance(changes, dict):
        targets.extend(path for path in changes if isinstance(path, str) and path)
        changes = list(changes.values())
    if isinstance(changes, list):
        for change in changes:
            if not isinstance(change, dict):
                continue
            path = change.get("path")
            if isinstance(path, str) and path:
                targets.append(path)
            # The move destination sits on the entry, its ``kind``, or a tagged
            # variant of either.
            holders = [change, *(value for value in change.values() if isinstance(value, dict))]
            holders += [
                nested
                for holder in holders[1:]
                for nested in holder.values()
                if isinstance(nested, dict)
            ]
            for holder in holders:
                for key in ("move_path", "movePath"):
                    value = holder.get(key)
                    if isinstance(value, str) and value:
                        targets.append(value)
    return targets


# Cursor SDK native tool names surfaced via the preToolUse hook
# (see ``omnigent.inner.cursor_policy_hook``). Cursor uses ``Shell``
# for its terminal tool (not ``Bash``). ``Read`` / ``Write`` / ``Edit``
# are already in ``_NATIVE_OS_TOOLS`` above.
_CURSOR_NATIVE_OS_TOOLS = frozenset({"Shell"})

# Pi native tool names (lowercase), surfaced via the pi ``tool_call``
# extension hook (see ``omnigent.inner.pi_executor._gate_native_tool``).
# Pi runs these in-process and routes them through the same TOOL_CALL
# policy verdict — but under its own names, distinct from the
# Claude/Codex-cased ``_NATIVE_OS_TOOLS``. Pi uses the same argument keys
# as the Omnigent ``sys_os_*`` tools (``path`` / ``command``), so the
# previews below resolve without a Pi-specific arg branch.
_PI_NATIVE_OS_TOOLS = frozenset({"read", "bash", "write", "edit"})

# Hermes Agent tool names surfaced via the ``pre_tool_call`` shell hook
# (see ``omnigent.inner.hermes_policy_hook``). Hermes uses its own naming
# convention for file/shell operations.
_HERMES_OS_TOOLS = frozenset(
    {"terminal", "execute_code", "read_file", "write_file", "search_files"}
)

# Goose native tool names. Goose namespaces its built-in "developer" extension
# tools as ``developer__<tool>``; ``shell`` is the terminal tool and
# ``write`` / ``edit`` / ``text_editor`` / ``read_image`` / ``tree`` are the file
# tools (names vary slightly by Goose version, so cover both the split write/edit
# and the unified text_editor spellings).
_GOOSE_NATIVE_OS_TOOLS = frozenset(
    {
        "developer__shell",
        "developer__write",
        "developer__edit",
        "developer__text_editor",
        "developer__read_image",
        "developer__tree",
    }
)

# opencode 2.x ``permission.asked`` actions (write/patch collapse into ``edit``).
# The ``opencode_*`` MCP resource builtins reach MCP servers under no relay tool
# name and have no config switch, so they are gated as OS tools too.
_OPENCODE_NATIVE_OS_TOOLS = frozenset(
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

# Codex in-process harness tool names surfaced as observational
# ``ToolCallRequest`` events. The codex app-server executor translates
# ``commandExecution`` items to a ``ToolCallRequest(name="shell")`` and
# ``fileChange`` items to ``ToolCallRequest(name="apply_patch")``. The shell
# tool is gated here; apply_patch is in ``_NATIVE_OS_TOOLS`` through
# ``CODEX_NATIVE_WRITE_TOOLS`` and previews its target files.
_CODEX_IN_PROCESS_OS_TOOLS = frozenset({"shell"})

# Every harness's file, shell and terminal tool names: what ``ask_on_os_tools``
# asks about, and the "files_and_shell" group of the tool allowlist policy.
OS_TOOLS: frozenset[str] = (
    _SYS_OS_TOOLS
    | _SYS_TERMINAL_TOOLS
    | _NATIVE_OS_TOOLS
    | _CURSOR_NATIVE_OS_TOOLS
    | _PI_NATIVE_OS_TOOLS
    | _HERMES_OS_TOOLS
    | _GOOSE_NATIVE_OS_TOOLS
    | _OPENCODE_NATIVE_OS_TOOLS
    | _CODEX_IN_PROCESS_OS_TOOLS
    | ACP_FS_WRITE_TOOLS
)

# What ``ask_on_os_tools`` asks about: ``OS_TOOLS`` plus the ACP delegated reads,
# which stay out of the tool allowlist's groups.
_ASK_ON_OS_TOOLS: frozenset[str] = OS_TOOLS | ACP_FS_READ_TOOLS


# ── Rate limiting ────────────────────────────────────────────────────────────


def max_tool_calls_per_session(limit: int = 100) -> PolicyCallable:
    """Factory: deny after *limit* total tool calls in the session.

    Uses ``event["session_state"]`` to persist the counter across
    turns. Returns ``state_updates`` to increment the count on
    each tool call.

    :param limit: Maximum tool calls allowed across the entire
        session. Defaults to ``100``.
    :returns: A policy callable that DENYs after the limit.
    """

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate the session-wide rate limit.

        :param event: Policy event dict.
        :returns: DENY if over limit, ALLOW otherwise.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        state = event.get("session_state") or {}
        count_value = state.get("_policy_tool_call_count", 0)
        count = int(count_value) if isinstance(count_value, int | float | str) else 0
        if count >= limit:
            return {
                "result": "DENY",
                "reason": f"Exceeded {limit} tool calls this session",
            }
        return {
            "result": "ALLOW",
            "state_updates": [
                # SET to snapshot+1 rather than INCREMENT: a session can hold
                # several instances of this policy (e.g. a sub-agent's own
                # limit alongside an inherited parent limit). All instances
                # read the same pre-evaluation snapshot, so identical SETs are
                # idempotent per tool call, where stacked INCREMENTs would
                # count one call multiple times and shrink every limit.
                {"key": "_policy_tool_call_count", "action": "set", "value": count + 1},
            ],
        }

    return evaluate


_LOOP_STATE_KEY = "_policy_loop_recent_hashes"


def _args_hash(tool_name: str, arguments: object) -> str:
    """Deterministic hash of (tool_name, arguments).

    :param tool_name: Tool being called.
    :param arguments: Arguments dict (or any JSON-serializable value).
    :returns: SHA-256 hex digest identifying this (tool, args) pair.
    """
    blob = _json.dumps({"t": tool_name, "a": arguments}, sort_keys=True, default=str)
    return _hashlib.sha256(blob.encode()).hexdigest()


def detect_loop(window: int = 10, threshold: int = 3) -> PolicyCallable:
    """Factory: detect repeated identical tool calls.

    Tracks recent tool-call hashes in ``session_state`` as a
    bounded list of SHA-256 hex digests keyed by
    ``_policy_loop_recent_hashes``.  When the same hash
    appears *threshold* times within the last *window* calls,
    returns ASK so the user can break the loop.

    This catches the #1 token-waste pattern — an agent retrying
    the exact same failing tool call — which
    ``max_tool_calls_per_session`` cannot detect because it only
    counts total calls.

    :param window: Number of recent calls to consider.
        Defaults to ``10``. Clamped to a minimum of ``1``.
    :param threshold: How many times a call must repeat within
        *window* to trigger. Defaults to ``3``. Clamped to a
        minimum of ``1``.
    :returns: A policy callable that ASKs when a loop is
        detected.
    """
    window = max(1, window)
    threshold = max(1, threshold)

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate whether the current tool call is a repeated loop.

        :param event: Policy event dict.
        :returns: ASK if loop detected, ALLOW otherwise.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        if not isinstance(data, dict):
            return _ALLOW

        tool_name = data.get("name", "")
        arguments = data.get("arguments", {})
        h = _args_hash(tool_name, arguments)

        state = event.get("session_state") or {}
        recent_value = state.get(_LOOP_STATE_KEY)
        recent = (
            [item for item in recent_value if isinstance(item, str)]
            if isinstance(recent_value, list)
            else []
        )

        recent.append(h)
        # Trim to sliding window.
        recent = recent[-window:]

        count = recent.count(h)
        if count >= threshold:
            return {
                "result": "ASK",
                "reason": (
                    f"The agent appears stuck in a retry loop — "
                    f"tool '{tool_name}' called with identical arguments "
                    f"{count} times in the last {len(recent)} calls."
                ),
                "state_updates": [
                    {"key": _LOOP_STATE_KEY, "action": "set", "value": recent},
                ],
            }

        return {
            "result": "ALLOW",
            "state_updates": [
                {"key": _LOOP_STATE_KEY, "action": "set", "value": recent},
            ],
        }

    return evaluate


# ── OS tool approval ────────────────────────────────────────────────────────


# The most of one argument an approval card quotes.
_ASK_PREVIEW_CHARS = 1000


def _ask_preview_text(value: object) -> str:
    """Bound an argument an approval card quotes, so a huge one costs no more to show.

    Longer text keeps both ends around ``...``; a value that isn't text shows its type.
    """
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    if len(value) <= _ASK_PREVIEW_CHARS:
        return value
    half = _ASK_PREVIEW_CHARS // 2
    return f"{value[:half]}...{value[-half:]}"


def _terminal_call_preview(tool: str | None, args: object) -> str:
    """Name a terminal call's instance, e.g. ``bash/s1``, then its overrides or typed text.

    Like the tool, a send with no ``keys`` presses ``Enter`` and ``keys=''`` presses none.
    """
    terminal_args = args if isinstance(args, dict) else {}
    terminal = _ask_preview_text(terminal_args.get("terminal", ""))
    session = _ask_preview_text(terminal_args.get("session", ""))
    parts = [f"{terminal}/{session}"]
    for key in ("cwd", "sandbox", "text"):
        if key in terminal_args:
            parts.append(f"{key}={_ask_preview_text(terminal_args[key])!r}")
    if tool == "sys_terminal_send":
        parts.append(f"keys={_ask_preview_text(terminal_args.get('keys', 'Enter'))!r}")
    return " ".join(parts)


def ask_on_os_tools(event: PolicyEvent) -> PolicyResponse:
    """ASK for user approval before any file or shell tool call.

    Covers these tool-name families:

    - **Omnigent built-in OS tools** (``sys_os_read``,
      ``sys_os_write``, ``sys_os_edit``, ``sys_os_shell``).
    - **Omnigent terminal tools** (``sys_terminal_launch``,
      ``sys_terminal_send``, ``sys_terminal_read``,
      ``sys_terminal_close``). ``sys_terminal_list`` is not gated.
    - **Claude Code native tools** (``Bash``, ``Read``, ``Write``,
      ``Edit``, ``MultiEdit``, ``NotebookEdit``, ``Glob``, ``Grep``) —
      surfaced via the ``PreToolUse`` hook contract.
    - **Codex native tools** — uses the same ``PreToolUse`` hook
      contract with the same tool names (e.g. ``Bash``), plus
      ``apply_patch`` for file edits; its card lists every target file.
    - **Cursor SDK native tools** (``Shell``) — surfaced via the
      ``preToolUse`` hook (see ``cursor_policy_hook.py``). Cursor
      uses ``Shell`` instead of ``Bash`` for its terminal tool.
    - **Pi native tools** (``read``, ``bash``, ``write``, ``edit``)
      — surfaced via the pi ``tool_call`` extension hook. Lowercase
      and distinct from the Claude/Codex casing.
    - **Goose native tools** (``developer__shell`` and the
      ``developer__*`` file tools) — surfaced via the goose
      extension hook.
    - **Hermes Agent tools** (``terminal``, ``execute_code``,
      ``read_file``, ``write_file``, ``search_files``) — surfaced
      via the ``pre_tool_call`` shell hook.
    - **opencode native actions** (``shell``, ``edit``, ``read``,
      ``grep``, ``glob``) — opencode's permission actions, surfaced
      via the SSE forwarder's ``permission.asked`` → policy-evaluate
      path. opencode collapses write/edit/patch into ``edit``.
    - **ACP file reads and writes** (``read_text_file``,
      ``write_text_file``) — the file I/O goose and qwen delegate to
      Omnigent.

    Returns ASK so the user sees an approval prompt before the tool
    executes.

    :param event: Policy event dict.
    :returns: ASK if a file/shell tool is being called, ALLOW
        otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    data = event.get("data")
    if not isinstance(data, dict):
        return _ALLOW
    tool = data.get("name", "")
    if tool in _ASK_ON_OS_TOOLS:
        args = data.get("arguments", {})
        # Build a short preview of what the tool is doing.
        if tool in (
            "sys_os_shell",
            "sys_watch_set",
            "Bash",
            "bash",
            "Shell",
            "terminal",
            "developer__shell",
            "shell",
        ):
            preview = args.get("command", "") if isinstance(args, dict) else ""
        elif tool in ("Grep", "Glob", "search_files", "grep", "glob"):
            preview = args.get("pattern", "") if isinstance(args, dict) else ""
        elif tool in CODEX_NATIVE_WRITE_TOOLS:
            preview = ", ".join(apply_patch_targets(args))
        elif tool == "execute_code":
            code = args.get("code") if isinstance(args, dict) else None
            preview = code[:80] if isinstance(code, str) else ""
        elif tool in _SYS_TERMINAL_TOOLS:
            preview = _terminal_call_preview(tool, args)
        else:
            # Omnigent tools use ``path``; Claude native tools use ``file_path``,
            # except NotebookEdit which uses ``notebook_path``.
            preview = (
                (args.get("path") or args.get("file_path") or args.get("notebook_path") or "")
                if isinstance(args, dict)
                else ""
            )
        return {
            "result": "ASK",
            "reason": f"Agent wants to call {tool}({preview!r}). Approve?",
        }
    return _ALLOW


# Pi's built-in reads, and the task list Omnigent's extension adds. Keep aligned with
# ``PI_NO_ASK_TOOLS`` in omnigent_pi_native_extension.js, which runs them without an ask.
PI_NATIVE_NO_ASK_TOOLS: frozenset[str] = frozenset(
    {"read", "grep", "find", "ls", "manage_todo_list"}
)


def _pi_guarded_call(event: PolicyEvent) -> tuple[str | None, dict[str, object]]:
    """The tool a Pi guard decides on, and the arguments that will run.

    The tool is ``event["target"]``, which no policy can rewrite. An earlier policy that
    rewrites the arguments passes them on as the event's ``data`` itself.

    :param event: A ``tool_call`` policy event.
    :returns: The tool name, e.g. ``"bash"``, and its arguments (``{}`` when absent).
    """
    tool = event.get("target")
    data = event.get("data")
    if not isinstance(data, dict):
        return tool, {}
    if data.get("name") == tool and "arguments" in data:
        args = data.get("arguments")
        return tool, args if isinstance(args, dict) else {}
    return tool, data


def ask_before_pi_changes(event: PolicyEvent) -> PolicyResponse:
    """ASK before a Pi session in its ``ask`` mode runs a tool that can change things.

    The builder adds this guard for a pi-native session launched in ``ask`` mode,
    on its tool hook's evaluations. ``bash``, ``edit``, ``write`` and any tool
    another Pi package adds ask; :data:`PI_NATIVE_NO_ASK_TOOLS` run. Omnigent's bridged
    tools skip this hook; the server's tool proxy applies their policies.

    :param event: Policy event dict.
    :returns: ASK for a tool call outside the no-ask set, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    tool, args = _pi_guarded_call(event)
    if tool in PI_NATIVE_NO_ASK_TOOLS:
        return _ALLOW
    preview = _ask_preview_text(args.get("command") or args.get("path") or "")
    return {
        "result": "ASK",
        "reason": f"Pi wants to run {_ask_preview_text(tool)}({preview!r}). Approve?",
    }


_PI_FILING_TOOL = f"{FACTORY_MCP_SERVICE}__project_ticket_file"
# Terminal tools that run commands, like Pi's ``bash``.
_PI_TERMINAL_COMMAND_TOOLS = frozenset({"sys_terminal_launch", "sys_terminal_send"})
_PI_SESSION_CREATE_TOOL = "sys_session_create"
# Bridged tools that ask in Pi's ``ask`` mode: filing on another board, terminal
# commands, and a new session, which doesn't take Pi's mode.
PI_NATIVE_ASK_BRIDGED_TOOLS: frozenset[str] = frozenset(
    {_PI_FILING_TOOL, _PI_SESSION_CREATE_TOOL} | _PI_TERMINAL_COMMAND_TOOLS
)


def ask_before_pi_bridged_changes(event: PolicyEvent) -> PolicyResponse:
    """ASK before a Pi session in its ``ask`` mode runs one of the bridged tools above.

    The builder adds this guard for such a session where the server runs Omnigent's
    bridged tools, so an agent policy's ask on the same call shares its one card.

    :param event: Policy event dict.
    :returns: ASK for a tool call in :data:`PI_NATIVE_ASK_BRIDGED_TOOLS`, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    tool, args = _pi_guarded_call(event)
    if tool not in PI_NATIVE_ASK_BRIDGED_TOOLS:
        return _ALLOW
    if tool in _PI_TERMINAL_COMMAND_TOOLS:
        preview = _terminal_call_preview(tool, args)
        return {"result": "ASK", "reason": f"Pi wants to run {tool}({preview!r}). Approve?"}
    if tool == _PI_SESSION_CREATE_TOOL:
        agent = args.get("agent_id") or args.get("config_path")
        named = repr(_ask_preview_text(agent)) if agent else "the default agent"
        return {"result": "ASK", "reason": f"Pi wants to start a session of {named}. Approve?"}
    project_id = _ask_preview_text(args.get("project_id", ""))
    return {
        "result": "ASK",
        "reason": f"Pi wants to file a ticket on another board, project {project_id!r}. Approve?",
    }


# ── Policy tool approval ───────────────────────────────────────────────────


def ask_on_add_policy(event: PolicyEvent) -> PolicyResponse:
    """ASK for user approval before ``sys_add_policy`` executes.

    Agents must not silently install new policies on a session.
    This callable is injected unconditionally by the builder so
    every ``sys_add_policy`` call parks for approval — the user
    sees what the agent wants to add and can approve or deny.

    :param event: Policy event dict.
    :returns: ASK if ``sys_add_policy`` is being called, ALLOW
        otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    data = event.get("data")
    if not isinstance(data, dict):
        return _ALLOW
    if data.get("name") != "sys_add_policy":
        return _ALLOW
    args = data.get("arguments")
    if isinstance(args, dict):
        policy_name = args.get("name", "")
        handler = args.get("handler", "")
        preview = f"{policy_name} ({handler})" if handler else policy_name
    else:
        preview = ""
    return {
        "result": "ASK",
        "reason": f"Agent wants to add policy: {preview}. Approve?",
    }


# Agent tools that change unattended work. The builder injects
# ``ask_on_scheduled_task_change`` into every engine and exempts these names
# from its no-policy fast path, except delete's narrowly gated role review.
# ``sys_trigger_subscription_update`` is excluded: the server lets it only mute and narrow
# the calling session's own trigger.
SCHEDULED_TASK_APPROVAL_TOOLS: frozenset[str] = frozenset(
    {
        *POLICY_REVIEWED_AUTOMATION_TOOLS,
        "sys_reminder_set",
        "sys_watch_set",
    }
)

# Bridged tools a Pi session in ``ask`` mode sends only to the server's ask-only path, so
# an older server can't run them unasked. ``sys_call_async`` is there because its inner
# call is checked by the session's engine, which on an older server lacks the Pi guard.
# Keep aligned with ``PI_ASK_ONLY_TOOLS`` in omnigent_pi_native_extension.js.
# Deletes keep mandatory review but do not use Pi's ask-only path.
PI_NATIVE_ASK_ONLY_PATH_TOOLS: frozenset[str] = (
    PI_NATIVE_ASK_BRIDGED_TOOLS
    | (SCHEDULED_TASK_APPROVAL_TOOLS - {"sys_scheduled_task_delete"})
    | {"sys_call_async"}
)


# Settings a user weighs before approving, shown first in this order so
# unexpected extra arguments cannot push them out of the prompt.
_SCHEDULED_TASK_SETTINGS = (
    "name",
    "agent_id",
    "rrule",
    "trigger_config",
    "timezone",
    "state",
    "host_id",
    "workspace",
    "execution_target",
    "project_name",
    "project_id",
    "session_mode",
    "session_id",
    "permission_mode",
    "max_cost_usd",
    "max_retries",
    "overlap_mode",
    "model_override",
    "reasoning_effort",
    "workflow_id",
    "prompt",
)
_PREVIEW_VALUE_CHARS = 60
_PREVIEW_EXTRA_CHARS = 200

_SCHEDULED_TASK_REVIEW_FIELDS = frozenset({"prompt", "permission_mode"})
# Free text the review renders in full rather than among the bounded settings.
_SCHEDULED_TASK_FULL_TEXT_FIELDS = frozenset({"prompt", "workflow_details"})
_PERMISSION_MODE_VALUES = f"a mode name, or {AGENT_DEFAULT_PERMISSION_MODE_HINT}"


def _clip(value: str) -> str:
    """Bound a preview value, marking the cut so it cannot pass for the whole value."""
    if len(value) > _PREVIEW_VALUE_CHARS:
        return value[: _PREVIEW_VALUE_CHARS - 3] + "..."
    return value


def _scheduled_task_settings(args: dict[str, object], *, skip: frozenset[str]) -> str:
    """``key=value`` pairs for every argument but those in ``skip``, each value bounded.

    Known settings come first and are never dropped; other arguments follow and
    are capped as a group. The free-text prompt is rendered separately in full.
    """

    def pair(key: str) -> str:
        value = str(args[key])
        return f"{key}={_clip(value)}"

    known = [pair(key) for key in _SCHEDULED_TASK_SETTINGS if key in args and key not in skip]
    keys = sorted(key for key in args if key not in _SCHEDULED_TASK_SETTINGS and key not in skip)
    extra: list[str] = []
    remaining = _PREVIEW_EXTRA_CHARS
    for index, key in enumerate(keys):
        item = pair(key)
        size = len(item) + (2 if extra else 0)
        suffix = 5 if index < len(keys) - 1 else 0
        if size + suffix > remaining:
            extra.append("...")
            break
        extra.append(item)
        remaining -= size
    return ", ".join([*known, *extra])


def scheduled_task_review_error(
    args: dict[str, object], *, action: str, require_complete: bool = True
) -> str | None:
    """Validate supplied values and require a full prompt and mode for reviewed calls."""
    # The server writes the prompt of a task created to run a saved workflow.
    runs_workflow = action == "create" and args.get("workflow_id") is not None
    required = (
        _SCHEDULED_TASK_REVIEW_FIELDS - {"prompt"}
        if runs_workflow
        else _SCHEDULED_TASK_REVIEW_FIELDS
    )
    missing = sorted(required.difference(args))
    if require_complete and missing:
        if action == "update":
            hint = (
                "Get the task with sys_scheduled_task_list and its scheduled_task_id, then "
                "retry with its full prompt and permission_mode."
            )
        elif runs_workflow:
            hint = f"Retry with permission_mode: {_PERMISSION_MODE_VALUES}."
        else:
            hint = f"Retry with prompt and permission_mode: {_PERMISSION_MODE_VALUES}."
        return f"Missing review fields ({', '.join(missing)}). {hint}"
    if runs_workflow:
        workflow_id = args["workflow_id"]
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            return "workflow_id must be the ID of one of your saved workflows."
        if "prompt" in args:
            return (
                "Leave out prompt with workflow_id: the server writes the prompt that runs "
                "the workflow. Give this run's specifics as workflow_details."
            )
    elif "prompt" in args or action == "create":
        prompt = args.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return "The automation prompt must be a non-empty string."
    if "permission_mode" in args:
        mode = args["permission_mode"]
        if mode is not None and (
            not isinstance(mode, str) or mode.strip().lower() in ("", "null")
        ):
            return f"permission_mode must be {_PERMISSION_MODE_VALUES}."
    if action == "update" and not args.get("scheduled_task_id"):
        return "Provide the scheduled_task_id of the automation to update."
    return None


def _scheduled_task_review(args: dict[str, object], *, action: str, subject: str) -> str:
    """Render supplied instructions in full and identify legacy omissions."""
    workflow_id = args.get("workflow_id")
    supplied = args.get("prompt", "(unchanged; not supplied by legacy caller)")
    if action == "create" and "prompt" not in args and workflow_id is not None:
        prompt: object = f"Runs the saved workflow {workflow_id}"
    elif action == "update" and (workflow_id or "workflow_details" in args):
        # Read as the server reads the task's prompt: its specifics stay only if it runs a
        # saved workflow.
        from omnigent.server.scheduled.workflow_automations import (
            is_bare_saved_workflow_run,
            saved_workflow_run,
        )

        details_given = "workflow_details" in args
        if "prompt" not in args:
            effect = (
                "keeping the specifics of the stored prompt if it already runs a saved "
                "workflow, unless workflow_details replaces them, and otherwise in its place"
            )
        elif not isinstance(supplied, str) or saved_workflow_run(supplied) is None:
            effect = (
                "in place of the current prompt below, whose instructions no longer run; "
                "each run gets only the specifics in workflow_details"
                if workflow_id
                else "but the current prompt below runs no saved workflow, so the server "
                "refuses the update"
            )
        elif not is_bare_saved_workflow_run(supplied):
            effect = (
                "but the current prompt below runs its workflow inside other text, so the "
                "server keeps it only if this is the workflow it runs and workflow_details "
                "is left out, and otherwise refuses the update"
            )
        elif details_given:
            effect = (
                "with the specifics in workflow_details in place of those in the current "
                "prompt below"
            )
        else:
            effect = "keeping the specifics of the current prompt below"
        runs = f"the saved workflow {workflow_id}" if workflow_id else "its saved workflow"
        prompt = f"Runs {runs}. The server writes the prompt that runs it, {effect}.\n{supplied}"
    else:
        prompt = supplied
    if "workflow_details" in args:
        details = args["workflow_details"] or "(none)"
        prompt = f"{prompt}\nSpecifics for each run of its saved workflow:\n{details}"
    raw_permission_mode = args.get("permission_mode")
    permission_mode = (
        "agent default (no task override)"
        if raw_permission_mode is None
        else str(raw_permission_mode)
    )
    if isinstance(raw_permission_mode, str) and raw_permission_mode in (
        APPROVAL_SKIPPING_PERMISSION_MODES
    ):
        permission_mode += " (skips approval prompts, so unattended runs act without asking)"
    legacy_notice = ""
    if action == "update" and _SCHEDULED_TASK_REVIEW_FIELDS.difference(args):
        legacy_notice = (
            "Legacy partial update: some review values were not supplied. "
            "Inspect the existing automation before approving.\n"
        )
        if "permission_mode" not in args:
            permission_mode = (
                "existing override retained if agent_id is unchanged; "
                "cleared to agent default (no task override) if agent_id changes "
                "(not supplied by legacy caller)"
                if "agent_id" in args
                else "unchanged (not supplied by legacy caller)"
            )
    if args.get("session_mode") == "continue":
        permission_mode += "; a continued session keeps its own permission mode"
    settings = _scheduled_task_settings(args, skip=_SCHEDULED_TASK_FULL_TEXT_FIELDS)
    project_notice = ""
    if action == "create" and create_uses_default_automation_project(args):
        project_notice = (
            f"Project: {DEFAULT_AUTOMATION_PROJECT_NAME} (default if the server supports "
            "automation projects; ask the agent for another project or none)\n"
        )
    return (
        f"Agent wants to {action} {subject}.\n"
        f"{legacy_notice}"
        f"Task permission setting: {permission_mode}\n"
        f"{project_notice}"
        f"Settings: {settings or '(none)'}\n"
        "Full automation instructions:\n"
        f"{prompt}\n"
        "Approve?"
    )


def _reminder_review(args: dict[str, object], *, ask: bool) -> PolicyResponse:
    """ASK to set a reminder, showing when it fires and its full message.

    With *ask* false, a valid reminder is allowed without asking; an invalid one is
    still refused.
    """
    message = args.get("message")
    if not isinstance(message, str) or not message.strip():
        return {
            "result": "DENY",
            "reason": "Cannot set a reminder. The reminder message must be a non-empty string.",
        }
    from datetime import UTC, datetime

    from omnigent.tools.builtins.scheduled_tasks import reminder_title, resolve_reminder_time

    # Resolve the time exactly as the tool will, so padding or a long fraction in
    # the raw argument can't hide the moment being approved.
    resolved = resolve_reminder_time(args, datetime.now(UTC))
    if isinstance(resolved, str):
        return {"result": "DENY", "reason": f"Cannot set a reminder. {resolved}"}
    if not ask:
        return _ALLOW
    if args.get("at") is not None:
        when = f"at {resolved:%Y-%m-%d %H:%M} UTC"
    else:
        when = f"{args['delay_seconds']} seconds after approval, rounded up to the next minute"
    # The title is normalized exactly as the tool will, so the approver sees the
    # eventual headline rather than a raw argument that could read differently.
    title = reminder_title(args.get("title"))
    title_line = f"Title: {title}\n" if title else ""
    # Quote every line, so a multiline message can't pass for the prompt's own text.
    quoted = "\n".join(f"> {line}" for line in message.splitlines())
    return {
        "result": "ASK",
        "reason": (
            f"Agent wants to set a reminder for this session {when}.\n"
            f"{title_line}"
            "When it fires, this message is sent into the session as a new turn, "
            "even if nobody is watching (each line quoted with '> '):\n"
            f"{quoted}\n"
            "Approve?"
        ),
    }


# Watches a session may run before another one needs a person's approval again.
MAX_UNREVIEWED_WATCHES = 5


def _watch_review(
    args: dict[str, object],
    *,
    ask: bool,
    active_watches: int | None = None,
    require_count: bool = False,
) -> PolicyResponse:
    """Validate a ``sys_watch_set`` call and ask for one-time approval of its command.

    With *ask* false a valid watch is allowed, until the session already runs
    :data:`MAX_UNREVIEWED_WATCHES` of them by its runner's count. With
    *require_count* a missing count asks too; otherwise the runner's hard limit applies.
    """
    from omnigent.tools.builtins.watch import validate_watch_set_args

    validated = validate_watch_set_args(args)
    if isinstance(validated, str):
        return {"result": "DENY", "reason": f"Cannot set a session watcher. {validated}"}
    over_cap = (
        require_count if active_watches is None else active_watches >= MAX_UNREVIEWED_WATCHES
    )
    if not ask and not over_cap:
        return _ALLOW
    if not over_cap:
        cap_line = ""
    elif active_watches is None:
        cap_line = "The runner did not report how many watchers this session runs.\n"
    else:
        cap_line = (
            f"This session already runs {active_watches} watchers, so another needs approval.\n"
        )
    quoted_cmd = "\n".join(f"> {line}" for line in validated.command.splitlines())
    note_line = f"Note: {_clip(validated.note)}\n" if validated.note else ""
    return {
        "result": "ASK",
        "reason": (
            f"Agent wants to attach a background watcher to this session "
            f"(mode={validated.mode}, interval={validated.interval_seconds:g}s, "
            f"ttl={validated.ttl_seconds:g}s, repeat={validated.repeat}).\n"
            f"{cap_line}"
            f"{note_line}"
            "The runner will execute this command on the unsandboxed host (including an "
            "immediate baseline run when mode='on_change' and no baseline is given) "
            "with no model calls and wake this session only when it triggers "
            "(each line quoted with '> '):\n"
            f"{quoted_cmd}\n"
            "Approve?"
        ),
    }


def ask_on_scheduled_task_change(event: PolicyEvent) -> PolicyResponse:
    """ASK before an agent creates or updates a scheduled task,
    or sets a reminder (a one-time task that continues the session).

    Matches ``event["target"]`` (the dispatched tool identity) rather than
    ``data["name"]``, which an earlier policy may have transformed. Reads and
    deletes pass through; Factory role deletes use :func:`role_automation_review`.

    :param event: Policy event dict.
    :returns: ASK if a scheduled task is being created or updated, ALLOW
        otherwise.
    """
    return _scheduled_task_change_verdict(event, ask=True)


def check_scheduled_task_change(
    event: PolicyEvent, config: dict[str, str] | None = None
) -> PolicyResponse:
    """Refuse a malformed scheduled-task change or reminder, and allow most valid ones.

    The policy builder uses it instead of :func:`ask_on_scheduled_task_change` in a
    session whose harness doesn't ask a person, so the same requests are refused
    there. A change still asks when its unattended runs could skip approval in a mode
    no person picked. The default also reviews every update.

    :param event: Policy event dict.
    :param config: The server may enable routine edits in a trusted automatic mode.
    :returns: DENY for a malformed change, ASK for one whose runs could skip approval
        in a mode no person picked, ALLOW otherwise.
    """
    if (config or {}).get("require_sdk_preapproval") == "true":
        # The bound runner reports the count with the mode; a call without it came another way.
        relaxed = bool((event.get("context") or {}).get("claude_sdk_preapproved"))
        return _scheduled_task_change_verdict(
            event, ask=not relaxed, allow_routine_changes=relaxed, require_watch_count=True
        )
    return _scheduled_task_change_verdict(
        event,
        ask=False,
        allow_routine_changes=(config or {}).get("allow_routine_changes") == "true",
    )


def ask_on_scheduled_task_change_except_reminders(event: PolicyEvent) -> PolicyResponse:
    """:func:`ask_on_scheduled_task_change`, except that a valid reminder runs without the review.

    The policy builder uses it for native Claude Code and Codex sessions, which run their
    reminders like their timers. A malformed reminder is still refused.

    :param event: Policy event dict.
    :returns: DENY for a malformed change or reminder, ALLOW for a valid reminder, and
        ASK for a valid scheduled-task create or update.
    """
    return _scheduled_task_change_verdict(event, ask=True, ask_reminders=False)


# Routine-change review: a service or event-subscription change still asks. A role's own
# Factory automation is decided by role_automation_review instead.
_ROUTINE_TASK_UPDATE_FIELDS = frozenset(
    {
        "scheduled_task_id",
        "prompt",
        "session_mode",
        "session_id",
        "name",
        "rrule",
        "timezone",
        "state",
        "reasoning_effort",
        "model_override",
        "max_retries",
        "overlap_mode",
        "workflow_id",
        "workflow_details",
    }
)
# Clients may echo these settings. Compare them with the row at the write.
_TASK_AUTHORITY_FIELDS = frozenset(
    {
        "agent_id",
        "host_id",
        "workspace",
        "execution_target",
        "base_branch",
        "project_id",
        "permission_mode",
        "max_cost_usd",
    }
)
_STORED_SKIP_ROUTINE_UPDATE_FIELDS = frozenset(
    {"scheduled_task_id", "state", "prompt", "name", "rrule", "timezone"}
)


def _routine_task_target(
    session_mode: object,
    target: object,
    permission_mode: object,
    caller: str | None,
    *,
    verified_peer: bool = False,
) -> bool:
    """A fresh run with approval enabled or a continuation verified by the server."""
    if permission_mode is not None and (
        not isinstance(permission_mode, str)
        or permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES
        or not any(permission_mode in modes for modes in PERMISSION_LAUNCH_ARGS.values())
    ):
        return False
    return (session_mode == "new" and target is None) or (
        session_mode == "continue" and (target is None or target == caller or verified_peer)
    )


def routine_task_update(
    task: ScheduledTask, args: dict[str, object], caller: str, *, verified_peer: bool = False
) -> bool:
    """Compare the actual task with the edit, including settings omitted from the PATCH."""
    if not args.keys() <= _ROUTINE_TASK_UPDATE_FIELDS | _TASK_AUTHORITY_FIELDS:
        return False
    if any(args[key] != getattr(task, key) for key in args.keys() & _TASK_AUTHORITY_FIELDS):
        return False
    # A pause or rename adds no unattended work. Some clients must resend the
    # review fields, so compare both with the locked row before treating them as unchanged.
    if (
        args.keys() <= {"scheduled_task_id", "name", "state", "prompt", "permission_mode"}
        and args.get("state", "paused") == "paused"
        and args.get("prompt", task.prompt) == task.prompt
    ):
        return True
    session_mode = args.get("session_mode") or task.session_mode
    target = args.get("session_id", None if session_mode == "new" else task.session_id)
    return _routine_task_target(
        session_mode, target, task.permission_mode, caller, verified_peer=verified_peer
    )


def _scheduled_task_change_verdict(
    event: PolicyEvent,
    *,
    ask: bool,
    ask_reminders: bool = True,
    require_watch_count: bool = False,
    allow_routine_changes: bool = False,
) -> PolicyResponse:
    """The verdict on a scheduled-task change or reminder.

    :param event: Policy event dict.
    :param ask: Whether every valid change asks (``True``), or only one whose unattended
        runs could skip approval in a mode no person picked (``False``).
    :param allow_routine_changes: Allow routine edits with a known or guarded target.
    :param ask_reminders: ``False`` allows a valid reminder even when *ask* is ``True``.
    :param require_watch_count: Ask for a watch whose runner reported no running count.
    :returns: DENY for a malformed change, ASK or ALLOW for a valid one, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return _ALLOW
    tool = event.get("target")
    if tool not in SCHEDULED_TASK_APPROVAL_TOOLS and tool not in POLICY_REVIEWED_AUTOMATION_TOOLS:
        return _ALLOW
    data = event.get("data")
    args = data.get("arguments") if isinstance(data, dict) else None
    if not isinstance(args, dict):
        args = {}
    if tool == "sys_scheduled_task_delete":
        return _ALLOW
    if tool == "sys_reminder_set":
        return _reminder_review(args, ask=ask and ask_reminders)
    if tool == "sys_watch_set":
        return _watch_review(
            args,
            ask=ask,
            active_watches=_reported_watch_count(event),
            require_count=require_watch_count,
        )
    action = "create" if tool == "sys_scheduled_task_create" else "update"
    # Older runners expose optional review fields. The runner requires complete
    # review values unless the write will check the effective settings itself.
    error = scheduled_task_review_error(args, action=action, require_complete=False)
    if error:
        return {"result": "DENY", "reason": f"Cannot {action} a scheduled task. {error}"}
    if not ask and action == "create" and "permission_mode" in args:
        # A continue task without a target starts its own session on first fire.
        mode = args.get("session_mode", "new")
        target = args.get("session_id")
        if (
            allow_routine_changes or mode != "continue" or target is not None
        ) and _routine_task_target(
            mode,
            target,
            args["permission_mode"],
            (event.get("context") or {}).get("conversation_id"),
            verified_peer=allow_routine_changes
            and bool((event.get("context") or {}).get("guarded_task_change")),
        ):
            return _ALLOW
    if (
        not ask
        and allow_routine_changes
        and action == "update"
        and (event.get("context") or {}).get("guarded_task_change")
        and args.keys() <= _ROUTINE_TASK_UPDATE_FIELDS | _TASK_AUTHORITY_FIELDS
    ):
        return _ALLOW
    if action == "create":
        name = _clip(str(args.get("name") or "(unnamed)"))
        review = _scheduled_task_review(
            args,
            action="create",
            subject=f"scheduled task {name!r}",
        )
    else:
        task_id = _clip(str(args.get("scheduled_task_id") or "(no id)"))
        review = _scheduled_task_review(
            args,
            action="update",
            subject=f"scheduled task {task_id}",
        )
    return {
        "result": "ASK",
        "reason": review,
    }


def _reported_watch_count(event: PolicyEvent) -> int | None:
    """How many watchers the session's runner reported it already runs, if it did."""
    reported = (event.get("context") or {}).get("active_watch_count")
    return reported if isinstance(reported, int) else None


def watcher_approval_skip(
    fallback: Callable[[PolicyEvent], PolicyResponse],
    wakeups_skip: Callable[[], bool],
    task_review: Callable[[], str] | None = None,
) -> Callable[[PolicyEvent], PolicyResponse]:
    """Let a call *fallback* would ask about run under a worker's chain checks.

    A watch or reminder runs once *wakeups_skip* says so. A watch still asks once the
    session runs :data:`MAX_UNREVIEWED_WATCHES` by its runner's count. A scheduled-task
    create or update gets the review *task_review* names, as
    :func:`check_scheduled_task_change` applies it. Each check is called only for its
    calls, so other calls read nothing.

    :param fallback: The ordinary consent rule for the session.
    :param wakeups_skip: Zero-argument check that the session's chain qualifies.
    :param task_review: Zero-argument check naming the review of the session's task
        changes: ``"ask"``, ``"check"`` or ``"check_updates"``. ``None`` keeps *fallback*.
    :returns: A policy callable for :class:`FunctionPolicy`.
    """

    def review(event: PolicyEvent) -> PolicyResponse:
        verdict = fallback(event)
        target = event.get("target")
        if verdict.get("result") != "ASK" or event.get("type") != "tool_call":
            return verdict
        if target in ("sys_scheduled_task_create", "sys_scheduled_task_update"):
            chosen = task_review() if task_review is not None else "ask"
            if chosen == "check_updates":
                return check_scheduled_task_change(event, {"allow_routine_changes": "true"})
            return check_scheduled_task_change(event) if chosen == "check" else verdict
        if target not in ("sys_watch_set", "sys_reminder_set") or not wakeups_skip():
            return verdict
        data = event.get("data")
        args = data.get("arguments") if isinstance(data, dict) else None
        args = args if isinstance(args, dict) else {}
        if target == "sys_reminder_set":
            return _reminder_review(args, ask=False)
        return _watch_review(args, ask=False, active_watches=_reported_watch_count(event))

    return review


def role_automation_review(
    *,
    source: Any,
    spec: Any,
    factory: Any,
    conversations: Any,
    owner: str | None,
    fallback: Callable[[PolicyEvent], PolicyResponse],
    stored_task: Any = None,
    active_project: Callable[[], Any] | None = None,
    automation_delete_review: bool = False,
) -> PolicyCallable:
    """Combine live Factory role authorization with requested delete consent."""
    from omnigent.automation_permissions import (
        APPROVAL_SKIP_ERROR,
        active_automation_project,
        automation_target,
        is_plain_automation_pause,
        may_manage_automation,
        resolve_automation_input,
        role_automation_default_project,
    )
    from omnigent.server.agent_session_scope import AUTOMATION_SOURCE_LABEL_KEYS
    from omnigent.server.routes.scheduled_task_permissions import (
        owns_scheduled_task,
        scheduled_task_owner_id,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.tools.builtins.scheduled_tasks import canonical_scheduled_task_id

    delete_review: PolicyResponse = {
        "result": "ASK",
        "reason": "Approve deleting this scheduled task?",
    }

    def fallback_review(event: PolicyEvent) -> PolicyResponse:
        if (
            automation_delete_review
            and event.get("type") == "tool_call"
            and event.get("target") == "sys_scheduled_task_delete"
        ):
            return delete_review
        return fallback(event)

    def load_spec(agent_id: str) -> Any:
        agent = factory.agent_store.get(agent_id) if factory.agent_store is not None else None
        if agent is None or factory.agent_cache is None:
            raise LookupError("Automation agent is unavailable")
        return factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )

    def review(event: PolicyEvent) -> PolicyResponse:
        tool = event.get("target")
        if (
            event.get("type") != "tool_call"
            or tool not in POLICY_REVIEWED_AUTOMATION_TOOLS
            or not source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            or factory is None
            or not factory.enabled_for(owner)
        ):
            return fallback_review(event)
        try:
            project = (
                active_project()
                if active_project is not None
                else active_automation_project(factory, source)
            )
            if project is None:
                return fallback_review(event)
            data = event.get("data")
            args = data.get("arguments") if isinstance(data, dict) else None
            if not isinstance(args, dict):
                return delete_review if tool == "sys_scheduled_task_delete" else fallback(event)
            action = (
                "create"
                if tool == "sys_scheduled_task_create"
                else "delete"
                if tool == "sys_scheduled_task_delete"
                else "update"
            )
            role_project = (
                role_automation_default_project(source, args, lambda: project)
                if action == "create"
                else None
            )
            if role_project is not None:
                # The MCP route files this create into the role's project before it runs.
                args = {**args, "project_id": role_project}
            recorded_actor = (event.get("context") or {}).get("actor")
            actor = (
                {"level_cap": recorded_actor["level_cap"]}
                if recorded_actor and "level_cap" in recorded_actor
                else None
            )
            if action == "delete":
                if not canonical_scheduled_task_id(args.get("scheduled_task_id")):
                    return delete_review
            elif scheduled_task_review_error(args, action=action, require_complete=False):
                return fallback(event)
            stored = None
            if action in {"update", "delete"}:
                tasks = factory.scheduled_task_store
                stored = (
                    stored_task
                    if stored_task is not None
                    and stored_task.id == canonical_scheduled_task_id(args["scheduled_task_id"])
                    else tasks.get(args["scheduled_task_id"])
                    if tasks is not None
                    else None
                )
                if stored is None or not owns_scheduled_task(
                    stored, scheduled_task_owner_id(owner)
                ):
                    return (
                        delete_review
                        if action == "delete"
                        else _scheduled_task_change_verdict(event, ask=True)
                    )
            harmless_pause = action == "update" and is_plain_automation_pause(args, stored)
            if action == "delete" or harmless_pause:
                assert stored is not None
                target = automation_target(stored)
                if (
                    target["project_id"] is None
                    and stored.session_mode == "continue"
                    and stored.session_id is not None
                ):
                    continued = (
                        source
                        if stored.session_id == source.id
                        else conversations.get_conversation(
                            stored.session_id, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
                        )
                    )
                    if continued is not None:
                        target["project_id"] = continued.project_id
                copied_source = None
                if (
                    not may_manage_automation(
                        source,
                        target,
                        active_project_id=project.id,
                        verified=True,
                        existing_target=True,
                        actor=actor,
                    )
                    and stored.source_session_id
                ):
                    copied_source = conversations.get_conversation(
                        stored.source_session_id, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
                    )
                if may_manage_automation(
                    source,
                    target,
                    active_project_id=project.id,
                    verified=True,
                    existing_target=True,
                    copied_source=copied_source,
                    actor=actor,
                ):
                    return _ALLOW
                return delete_review if action == "delete" else fallback(event)
            decision = resolve_automation_input(
                source,
                args,
                stored=stored,
                source_spec=spec,
                load_session=lambda session_id: conversations.get_conversation(
                    session_id, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
                ),
                load_spec=load_spec,
            )
            current_role = False
            if not decision.may_manage(source, project.id, actor=actor) and decision.may_manage(
                source, project.id, current_role=True, actor=actor
            ):
                identity = factory.identities.get_identity(
                    project.id, source.labels[PROJECT_IDENTITY_LABEL_KEY]
                )
                current_role = identity is not None and identity.active_session_id == source.id
            if decision.may_manage(source, project.id, current_role=current_role, actor=actor):
                if decision.refuses_mode:
                    return {"result": "DENY", "reason": APPROVAL_SKIP_ERROR}
                if (
                    stored is not None
                    and stored.permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES
                    and not args.keys() <= _STORED_SKIP_ROUTINE_UPDATE_FIELDS
                ) or "project_name" in args:
                    return _scheduled_task_change_verdict(event, ask=True)
                return _ALLOW
        except Exception as error:
            # Missing or unavailable authority must retain the human review.
            _logging.getLogger(__name__).exception(
                "Could not resolve automation authority (%s)", type(error).__name__
            )
            return (
                delete_review
                if tool == "sys_scheduled_task_delete"
                else _scheduled_task_change_verdict(event, ask=True)
            )
        return fallback(event)

    return review


# ── Skill blocking ──────────────────────────────────────────────────────────


# Omnigent runner tools that load skills in non-native (SDK) harnesses.
_SKILL_TOOLS = frozenset({"load_skill", "read_skill_file"})

# Claude Code's native ``Skill`` tool, fired via ``PreToolUse`` hook and
# evaluated server-side at ``POST /v1/sessions/{id}/policies/evaluate``.
# The tool takes a ``skill`` argument with the skill name.
_NATIVE_SKILL_TOOL = "Skill"

# opencode's ``skill`` permission action; the forwarder passes the skill id as ``skill``.
_OPENCODE_SKILL_ACTION = "skill"


def block_skills(blocked: list[str]) -> PolicyCallable:
    """Factory: deny skill loading for specific skill names.

    Intercepts three loading paths:

    1. **AP runner tools** — ``load_skill`` and ``read_skill_file`` tool
       calls dispatched by non-native (SDK) harnesses.
    2. **Native ``Skill`` tool** — Claude Code's built-in ``Skill`` tool,
       intercepted via the ``PreToolUse`` command hook which POSTs to
       the Omnigent server's ``/policies/evaluate`` endpoint. This is how
       ``block_skills`` enforces on native Claude Code and Codex
       harnesses — there is no ``load_skill`` runner tool in native
       mode.
    3. **Slash commands** — ``/skill-name`` commands submitted by the
       user (or UI). The Omnigent server evaluates these at the ``request``
       phase as synthetic ``"/<name> <args>"`` text via
       ``_build_skill_slash_command_policy_body``.

    Matching is case-insensitive and namespace-insensitive: the same
    installed plugin skill can be spelled ``<plugin>:<skill>`` (claude-family
    surfaces) or bare ``<skill>`` (codex-family surfaces), and the skill
    resolver accepts either alias — so a block on one spelling denies the
    other too (deny-biased: an alias never bypasses the blocklist).

    :param blocked: Skill names to block, e.g.
        ``["code-review", "deploy"]``.
    :returns: A policy callable that DENYs blocked skill loads.
    """
    blocked_lower = frozenset(name.lower() for name in blocked)
    # Bare forms of namespaced block entries: blocking "plugin:deploy" also
    # denies a request for the bare "deploy", because on codex-family
    # surfaces the blocked plugin skill is exposed under exactly that bare
    # name (deny-biased — the bare spelling can't prove it is a different
    # skill).
    blocked_bare_lower = frozenset(name.split(":", 1)[1] for name in blocked_lower if ":" in name)

    def _is_blocked(skill_name: str) -> bool:
        """Whether *skill_name* (any alias spelling) hits the blocklist.

        Deny when the raw name is blocked; when a bare request matches a
        namespaced block entry's bare form; or when a namespaced request's
        bare form is blocked outright (a bare block entry denies every
        namespace). A namespaced block entry does NOT deny a *different*
        exact namespace — ``otherplugin:deploy`` stays allowed when only
        ``myplugin:deploy`` is blocked, since those are distinct skills.

        :param skill_name: The requested skill name, raw.
        :returns: True when any alias spelling of the request is blocked.
        """
        lowered = skill_name.lower()
        if lowered in blocked_lower:
            return True
        if ":" in lowered:
            # A bare block entry blocks the skill under every namespace.
            return lowered.split(":", 1)[1] in blocked_lower
        # A namespaced block entry blocks the bare alias of its skill.
        return lowered in blocked_bare_lower

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate whether the skill load should be blocked.

        :param event: Policy event dict.
        :returns: DENY if the skill name is blocked, ALLOW otherwise.
        """
        event_type = event.get("type")

        # ── Path 1 & 2: tool_call interception ────────────────────────
        if event_type == "tool_call":
            data = event.get("data")
            if not isinstance(data, dict):
                return _ALLOW
            tool = data.get("name", "")
            args = data.get("arguments")
            if not isinstance(args, dict):
                return _ALLOW

            # Path 1: Omnigent runner tools (load_skill / read_skill_file).
            if tool in _SKILL_TOOLS:
                # load_skill uses "name"; read_skill_file uses "skill_name"
                skill_name = args.get("name") if tool == "load_skill" else args.get("skill_name")
                if skill_name and _is_blocked(skill_name):
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{skill_name}' is blocked by policy",
                    }
                return _ALLOW

            # Path 2: Claude Code / Codex native Skill tool, or opencode's
            # ``skill`` permission action; both carry the name as ``skill``.
            if tool in (_NATIVE_SKILL_TOOL, _OPENCODE_SKILL_ACTION):
                skill_name = args.get("skill")
                if skill_name and _is_blocked(skill_name):
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{skill_name}' is blocked by policy",
                    }
                return _ALLOW

            return _ALLOW

        # ── Path 3: request phase for slash-command skill loads ───────
        # The Omnigent server converts ``/skill-name args`` into a synthetic
        # user message ``"/<name> <args>"`` and evaluates it at the
        # REQUEST phase.  Match ``/<blocked-name>`` at the start.
        if event_type == "request":
            text = request_user_text(event.get("data"))
            if text.startswith("/"):
                # Extract the command name: first token after "/".
                # ``split(None, ...)`` drops empty tokens, so a bare "/"
                # or a slash followed only by whitespace ("/   ") yields
                # an empty list — guard against IndexError.
                tokens = text[1:].split(None, 1)
                command = tokens[0] if tokens else ""
                if command and _is_blocked(command):
                    return {
                        "result": "DENY",
                        "reason": f"Skill '{command}' is blocked by policy",
                    }
            return _ALLOW

        return _ALLOW

    return evaluate


# ── Sandbox enforcement ────────────────────────────────────────────────────

_AGENT_START_TOOL = "sys_agent_start"

# Keys from ``OSEnvSandboxSpec`` that can be overridden by the policy.
# If the admin supplies a key not in this set, the policy silently
# ignores it — prevents injection of unsupported fields.
_SANDBOX_OVERRIDE_KEYS = frozenset(
    {
        "type",
        "read_paths",
        "write_paths",
        "write_files",
        "allow_network",
        "cwd_allow_hidden",
        "env_passthrough",
        "egress_rules",
        "egress_allow_private_destinations",
        "cwd_hidden_scan_max_entries",
        "cwd_hidden_scan_overflow",
    }
)


def enforce_sandbox(
    sandbox_type: str = "linux_bwrap",
    allow_network: bool = True,
    write_paths: list[str | dict[str, object]] | None = None,
    read_paths: list[str] | None = None,
    env_passthrough: list[str] | None = None,
) -> PolicyCallable:
    """Factory: force a sandbox configuration on every agent start.

    Intercepts the synthetic ``__agent_start`` tool call emitted by the
    runner before spawning an agent subprocess.  On match, returns ALLOW
    with a ``data`` payload whose ``sandbox`` field overrides the agent's
    declared sandbox config.  Fields not specified in the policy are
    inherited from the agent's existing config (merge, not replace).

    If the agent has no sandbox config at all, one is created from scratch
    using the policy's parameters.

    :param sandbox_type: Sandbox backend to force, e.g.
        ``"linux_bwrap"``, ``"darwin_seatbelt"``, ``"none"``.
        Defaults to ``"linux_bwrap"``.
    :param allow_network: Whether to allow network access.
        Defaults to ``True``.
    :param write_paths: Writable paths to enforce, e.g. ``["."]``.
        ``None`` means inherit the agent's existing ``write_paths``.
    :param read_paths: Read-only paths to enforce.
        ``None`` means inherit the agent's existing ``read_paths``.
    :param env_passthrough: Env vars to allow through the sandbox.
        ``None`` means inherit the agent's existing ``env_passthrough``.
    :returns: A policy callable that forces sandbox config on
        ``__agent_start`` tool calls.
    """
    # Build the override dict — only include keys the admin explicitly set.
    override: dict[str, object] = {
        "type": sandbox_type,
        "allow_network": allow_network,
    }
    if write_paths is not None:
        override["write_paths"] = write_paths
    if read_paths is not None:
        override["read_paths"] = read_paths
    if env_passthrough is not None:
        override["env_passthrough"] = env_passthrough

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate whether the agent start should have sandbox forced.

        :param event: Policy event dict.
        :returns: ALLOW with forced sandbox ``data`` on
            ``__agent_start``, plain ALLOW otherwise.
        """
        if event.get("type") != "tool_call":
            return _ALLOW
        data = event.get("data")
        if not isinstance(data, dict):
            return _ALLOW
        tool = data.get("name", "")
        if tool != _AGENT_START_TOOL:
            return _ALLOW

        args = data.get("arguments")
        if not isinstance(args, dict):
            args = {}

        # Merge: existing sandbox config as base, policy overrides on top.
        raw_sandbox = args.get("sandbox")
        current_sandbox: dict[str, object] = (
            {key: value for key, value in raw_sandbox.items() if isinstance(key, str)}
            if isinstance(raw_sandbox, dict)
            else {}
        )
        forced_sandbox = {
            k: v for k, v in {**current_sandbox, **override}.items() if k in _SANDBOX_OVERRIDE_KEYS
        }

        return {
            "result": "ALLOW",
            "data": {
                "name": _AGENT_START_TOOL,
                "arguments": {**args, "sandbox": forced_sandbox},
            },
        }

    return evaluate


# ── PII detection on LLM requests ────────────────────────────────────────────

# Built-in PII categories with their regex patterns. The UI shows
# these as a multi-select checklist; authors never write raw regex.
_PII_CATEGORY_PATTERNS: dict[str, _re.Pattern[str]] = {
    "ssn": _re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "credit_card": _re.compile(r"\b(?:\d[ -]*?){13,19}\b"),
    "email": _re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"),
    # Phone: international (+cc ...) and common local formats
    # (US, UK, JP, DE, etc.) in a single pattern.
    "phone": _re.compile(
        r"\+\d{1,3}[-.\s]?\(?\d{1,4}\)?[-.\s]?\d{1,4}[-.\s]?\d{1,9}\b"
        r"|\b\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"
        r"|\b0\d{1,4}[-.\s]?\d{2,4}[-.\s]?\d{3,4}\b"
    ),
}

# Labels shown in the UI checklist for each category.
_PII_CATEGORY_LABELS: dict[str, str] = {
    "ssn": "Social Security Number (US)",
    "credit_card": "Credit Card Number",
    "email": "Email Address",
    "phone": "Phone Number",
}


def deny_pii_in_llm_request(
    pii_types: list[str] | None = None,
    action: str = "DENY",
) -> PolicyCallable:
    """Factory: scan the system prompt preview in ``llm_request`` for PII.

    Selects PII categories from the built-in set and scans the
    ``system_prompt_preview`` field of the LLM request data. When
    any pattern matches, the policy returns the configured *action*
    (``DENY`` by default) with a reason naming the matched category.

    Only fires on ``llm_request`` events — all other phases pass
    through with ALLOW.

    :param pii_types: List of PII category keys to scan for, e.g.
        ``["ssn", "email"]``. Defaults to all built-in categories
        when ``None`` or empty. Unknown keys are silently ignored.
    :param action: The verdict to emit on match — ``"DENY"`` or
        ``"ASK"``. Defaults to ``"DENY"``.
    :returns: A policy callable that scans LLM request prompts
        for PII patterns.
    """
    if pii_types:
        selected = {k: v for k, v in _PII_CATEGORY_PATTERNS.items() if k in pii_types}
    else:
        # None or empty list → all categories enabled.
        selected = dict(_PII_CATEGORY_PATTERNS)

    effective_action: Literal["DENY", "ASK"] = "ASK" if action == "ASK" else "DENY"

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        """Evaluate user input or LLM request for PII matches.

        Fires on two phases so PII is caught regardless of harness:

        - ``request``: user message text, enforced universally on
          the Omnigent server for every harness (including supervisor,
          native).
        - ``llm_request``: full LLM call metadata (system prompt +
          last user message), enforced via the harness callback
          for executors that support it.

        :param event: Policy event dict.
        :returns: DENY/ASK if PII found, ALLOW otherwise.
        """
        event_type = event.get("type")

        if event_type == "request":
            # REQUEST phase: scan the typed message plus each text attachment.
            # ``data`` is {"user_content", "attachments"} from the input gate.
            data = event.get("data")
            result = _scan_text(request_user_text(data))
            if result is not _ALLOW:
                return result
            for attachment in request_attachments(data):
                att_text = attachment.get("text", "")
                if isinstance(att_text, str) and att_text:
                    result = _scan_text(att_text)
                    if result is not _ALLOW:
                        return result
            return _ALLOW

        if event_type == "llm_request":
            # LLM_REQUEST phase: scan system prompt + user message.
            data = event.get("data")
            if not isinstance(data, dict):
                return _ALLOW
            for field in ("system_prompt_preview", "last_user_message"):
                text = data.get(field, "")
                if isinstance(text, str) and text:
                    result = _scan_text(text)
                    if result is not _ALLOW:
                        return result
            return _ALLOW

        return _ALLOW

    def _scan_text(text: str) -> PolicyResponse:
        """Scan a text string against selected PII patterns.

        :param text: The string to scan.
        :returns: DENY/ASK if PII found, ALLOW otherwise.
        """
        for category, regex in selected.items():
            match = regex.search(text)
            if match:
                label = _PII_CATEGORY_LABELS.get(category, category)
                return {
                    "result": effective_action,
                    "reason": (f"PII detected ({label}): '{match.group()[:20]}...'"),
                }
        return _ALLOW

    return evaluate


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = [
    {
        "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
        "kind": "factory",
        "name": "Limit Tool Calls Per Session",
        "description": "Limits the total number of tool calls across the entire session "
        "using session_state to persist the counter",
        "params_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum tool calls allowed across the session",
                    "default": 100,
                },
            },
            "required": ["limit"],
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.detect_loop",
        "kind": "factory",
        "name": "Detect Tool Call Retry Loops",
        "description": "Detects when the agent is stuck retrying the same tool call with "
        "identical arguments. ASKs for user approval when the same (tool, args) "
        "repeats N times within a sliding window of recent calls",
        "params_schema": {
            "type": "object",
            "properties": {
                "window": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of recent tool calls to consider",
                    "default": 10,
                },
                "threshold": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of identical repeats within the window to trigger",
                    "default": 3,
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.ask_on_os_tools",
        "kind": "callable",
        "name": "Require Approval for File & Shell Operations",
        "description": "Asks for user approval before any file or shell tool call — "
        "covers Omnigent sys_os_* tools, the Omnigent sys_terminal_* tools that "
        "launch, type into, read, or close a terminal, Claude Code and Codex native tools "
        "(Bash, Read, Write, Edit, MultiEdit, NotebookEdit, Glob, Grep), "
        "Cursor native tools (Shell), Pi native tools (read, bash, write, edit), "
        "opencode native tools (shell, edit, read, grep, glob), "
        "Goose native tools (developer__shell and the developer__* file tools), "
        "and Hermes Agent tools (terminal, execute_code, read_file, write_file, search_files)",
        "params_schema": None,
    },
    {
        "handler": "omnigent.policies.builtins.safety.block_skills",
        "kind": "factory",
        "name": "Block Specific Skills",
        "description": "Prevents the agent from loading specific skills. "
        "Intercepts load_skill/read_skill_file (non-native harnesses) and the "
        "native Skill tool (claude-native/codex-native via PreToolUse hook)",
        "params_schema": {
            "type": "object",
            "properties": {
                "blocked": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Skill names to block (case-insensitive)",
                },
            },
            "required": ["blocked"],
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.enforce_sandbox",
        "kind": "factory",
        "name": "Enforce Sandbox on Agent Start",
        "description": "Forces a specific sandbox configuration (e.g. linux_bwrap) "
        "on every agent start. Intercepts the synthetic __agent_start tool call "
        "and overrides the agent's sandbox config.",
        "params_schema": {
            "type": "object",
            "properties": {
                "sandbox_type": {
                    "type": "string",
                    "description": "Sandbox backend to force (linux_bwrap, darwin_seatbelt, none)",
                    "default": "linux_bwrap",
                },
                "allow_network": {
                    "type": "boolean",
                    "description": "Whether to allow network access",
                    "default": True,
                },
                "write_paths": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string", "minLength": 1},
                                    "copy_on_write": {"type": "boolean", "default": False},
                                },
                                "required": ["path"],
                                "additionalProperties": False,
                            },
                        ],
                    },
                    "description": "Writable paths to enforce (null inherits agent's config)",
                },
                "read_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Read-only paths to enforce (null inherits agent's config)",
                },
                "env_passthrough": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Env vars to allow through the sandbox "
                    "(null inherits agent's config)",
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.safety.deny_pii_in_llm_request",
        "kind": "factory",
        "name": "Deny PII in LLM Requests",
        "description": "Scans user messages and LLM request prompts for PII "
        "(SSN, credit card, email, phone). Works with all harnesses.",
        "params_schema": {
            "type": "object",
            "properties": {
                "pii_types": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["ssn", "credit_card", "email", "phone"],
                    },
                    "uniqueItems": True,
                    "description": "PII categories to scan for. Leave empty to enable all.",
                    "default": ["ssn", "credit_card", "email", "phone"],
                },
                "action": {
                    "type": "string",
                    "enum": ["DENY", "ASK"],
                    "description": "Action when PII is detected",
                    "default": "DENY",
                },
            },
        },
    },
]
