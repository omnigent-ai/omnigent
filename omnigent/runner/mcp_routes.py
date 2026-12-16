"""Runner routes for MCP tool execution, summarization, and elicitation replies."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from omnigent.llms.client import Client as LLMClient
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runner.tool_dispatch import AsyncResultWake, UnknownSessionWorkspace
    from omnigent.runtime.filesystem_registry import FilesystemRegistry
    from omnigent.server.scheduled.trigger_check import TriggerCheckRequest
    from omnigent.terminals.registry import TerminalRegistry

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from omnigent.debug_logging import runner_primary_session_id
from omnigent.errors import OmnigentError
from omnigent.host.mcp_inventory import ClaudeLaunchSelection
from omnigent.llms.summarize import (
    build_summarization_input,
    build_summarization_prompt,
    extract_summary_text,
)
from omnigent.mcp_disabled_servers import mcp_config_flag_values
from omnigent.models.model_override import is_databricks_model_id
from omnigent.runner.app_support import (
    SpecResolver,
    _BodyRequest,
    _client_safe_error_detail,
    _SpecEntry,
)
from omnigent.runner.mcp_execution_registry import (
    McpExecutionConflict,
    McpExecutionRegistry,
    McpExecutionResult,
)
from omnigent.runner.native import (
    _forward_harness_response,
    _resolved_workdir_for_spec,
    _unwrap_resolved_spec,
)
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, NoLiveHarnessError
from omnigent.spec.types import AgentSpec
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger("omnigent.runner.app")


# Lazy singleton LLM client for the runner process. Created on first use so
# the runner does not import llms at startup (imports are expensive and the
# /v1/summarize endpoint is optional). The concrete type is imported only
# during type checking to keep the runtime import graph lazy.
_runner_llm_client: LLMClient | None = None


# Launch arguments that change MCP selection and have no model here: they are not
# part of a normal Omnigent launch, so such sessions decline rather than guess.
_UNMODELED_MCP_ARGS = frozenset(
    {
        "--plugin",
        "--plugin-url",
        "--enable-all-project-mcp-servers",
        "--disable-all-project-mcp-servers",
    }
)
# A launch's own settings and MCP config are read as additional layers; anything
# bigger than this is treated as unparsable rather than read.
_LAUNCH_VALUE_MAX_BYTES = 1024 * 1024
# The procfs walk's aggregate budget: process nodes visited, and thread
# children files read, before the walk declines conservatively.
_PROCFS_WALK_MAX_NODES = 512
_PROCFS_WALK_MAX_READS = 2048


def _flag_values(args: Sequence[str], flag: str) -> list[str]:
    """Every value of ``flag``, in order, from ``--flag value`` and ``--flag=value``."""
    values: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            break
        if token == flag and index + 1 < len(args):
            values.append(args[index + 1])
            index += 2
            continue
        if token.startswith(f"{flag}="):
            values.append(token.partition("=")[2])
        index += 1
    return values


def _parse_launch_json(value: str, launch_cwd: Path | None) -> dict[str, object] | None:
    """One ``--settings``/``--mcp-config`` value: inline JSON, or a small file.

    A relative path resolves against ``launch_cwd`` — the CLI process's own working
    directory, never the runner's, so the check reads the file the launch reads.
    ``None`` when the value is neither a readable object-shaped JSON nor a readable
    file, so the caller can decline rather than guess what the launch would load.
    """
    from omnigent.harnesses.claude_native.caller_settings import _read_caller_settings

    payload = value
    if not value.lstrip().startswith("{"):
        path = Path(value)
        if not path.is_absolute():
            if launch_cwd is None:
                return None
            path = launch_cwd / path
        try:
            payload = _read_caller_settings(path, nofollow=True)
        except (OSError, ValueError):
            return None
    try:
        parsed: object = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _claude_cli_pid(
    pane_pid: int | None, executables: tuple[str, ...] = ("claude",)
) -> int | None:
    """The Claude CLI process of one session terminal, from its pane's process tree.

    The pane's foreground process may be a wrapper chain, so descendants are scanned
    for the process the terminal owns: its executable is ``claude``, or the basename
    of the session's configured Claude command. A fresh launch
    carries no session argument at all, and a resumed one carries Claude's own
    external session id — neither names the Omnigent conversation — so ownership of
    the pane, not any argument value, selects the process. Exactly one such process
    resolves; none, or several, declines.

    Only process ids and executable names are read; no argument or environment value
    is logged.
    """
    if pane_pid is None:
        return None
    if sys.platform != "linux" or pane_pid <= 0:
        return None

    # The walk is bounded by an aggregate node and thread-read budget; an
    # exhausted traversal cannot establish uniqueness, so it declines.
    nodes_left = _PROCFS_WALK_MAX_NODES
    reads_budget = [_PROCFS_WALK_MAX_READS]

    def cmdline(pid: int) -> list[bytes]:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                raw = handle.read(_LAUNCH_VALUE_MAX_BYTES)
        except OSError:
            return []
        parts = raw.split(b"\0")
        if parts and parts[-1] == b"":
            # Only the terminating NUL is dropped: an empty argument —
            # ``--setting-sources ""`` — stays a flag with an empty value.
            parts.pop()
        return parts

    def children_of(pid: int, budget: list[int]) -> list[int] | None:
        # Every task of the process contributes its children: a wrapper may
        # fork the CLI from a non-leader thread. A budgeted-out read returns
        # None — an exhausted traversal cannot establish uniqueness.
        result: list[int] = []
        try:
            tasks = os.listdir(f"/proc/{pid}/task")
        except OSError:
            return result
        for tid in tasks:
            if budget[0] <= 0:
                return None
            budget[0] -= 1
            try:
                with open(f"/proc/{pid}/task/{tid}/children", "rb") as handle:
                    raw = handle.read(1 << 20)
            except OSError:
                continue
            for part in raw.split():
                try:
                    result.append(int(part))
                except ValueError:
                    continue
        return result

    pending = [pane_pid]
    seen: set[int] = set()
    candidates: list[int] = []
    while pending:
        if nodes_left <= 0:
            return None
        nodes_left -= 1
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        tokens = cmdline(pid)
        # No unique live Claude CLI belongs to this pane.
        is_claude_cli = bool(tokens) and (
            os.path.basename(tokens[0].decode("utf-8", "replace")) in executables
        )
        if is_claude_cli:
            candidates.append(pid)
        children = children_of(pid, reads_budget)
        if children is None:
            # The budget ran out mid-walk: descendants past it are unknown,
            # so uniqueness cannot be established and the walk declines.
            return None
        pending.extend(children)
    return candidates[0] if len(candidates) == 1 else None


def _configured_claude_executables(workspace: Path) -> tuple[str, ...]:
    """The executable names this session's Claude command may run under.

    The same resolution the terminal's launcher performed for the session's
    workspace — the supported command override — so a session configured with a
    renamed or relocated CLI is still found by its own executable name.
    """
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_command

    names = {"claude"}
    try:
        command = resolve_harness_command(
            "claude-native",
            default="claude",
            cfg=load_effective_config(workspace=workspace),
        )
    except Exception:  # noqa: BLE001 — an unreadable config only narrows the match
        return ("claude",)
    first = command.strip().split(" ")[0] if command.strip() else ""
    if first:
        names.add(os.path.basename(first) or first)
    return tuple(sorted(names))


def _claude_cli_context(pid: int) -> ClaudeSessionLaunch | None:
    """The Claude CLI process's environment, directory and MCP selection.

    Reads the process's ``environ``, ``cmdline`` and ``cwd`` from procfs. Values are
    never logged. ``None`` when any of them cannot be read.
    """

    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            env_raw = handle.read(8 * _LAUNCH_VALUE_MAX_BYTES)
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            parts = handle.read(_LAUNCH_VALUE_MAX_BYTES).split(b"\0")
        if parts and parts[-1] == b"":
            # Only the terminating NUL is dropped; empty values stay empty.
            parts.pop()
        argv = [part.decode("utf-8", "replace") for part in parts]
        cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        return None
    env: dict[str, str] = {}
    for part in env_raw.split(b"\0"):
        key, separator, value = part.partition(b"=")
        if separator:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")

    # The Claude CLI's own argv carries every effective flag, whatever wrapper
    # chain started it; the same parsing as a direct launch reads it.
    selection = _parse_launch_arguments(argv, cwd)
    if selection is None:
        return None
    return ClaudeSessionLaunch(env, cwd, selection=selection)


def _parse_launch_arguments(
    argv: Sequence[str], launch_cwd: Path | None
) -> ClaudeLaunchSelection | None:
    """The MCP selection a Claude argv spells, or ``None`` when it cannot be modeled.

    ``launch_cwd`` is the CLI process's working directory: relative ``--settings``,
    ``--mcp-config`` and ``--plugin-dir`` paths resolve against it, exactly where the
    CLI itself resolves them.
    """
    for token in argv:
        head, _separator, _value = token.partition("=")
        if head in _UNMODELED_MCP_ARGS:
            return None
    # Claude honours only the last --settings flag, so only that value counts;
    # an unreadable value anywhere still declines the listing.
    settings: list[Mapping[str, object]] = []
    for value in _flag_values(argv, "--settings"):
        parsed = _parse_launch_json(value, launch_cwd)
        if parsed is None:
            return None
        settings = [parsed]
    mcp_tables: list[Mapping[str, object]] = []
    # Variadic, as the CLI parses it: one --mcp-config may name several values,
    # and every one of them joins the launch's fleet — a server named by two of
    # them is ambiguous, not merely hidden behind the first.
    for value in mcp_config_flag_values(list(argv)):
        parsed = _parse_launch_json(value, launch_cwd)
        if parsed is None:
            return None
        mcp_tables.append(parsed)
    strict = any(token == "--strict-mcp-config" for token in argv)
    if any(
        _plugin_dir_defines_servers(value, launch_cwd)
        for value in _flag_values(argv, "--plugin-dir")
    ):
        return None
    from omnigent.harnesses.claude_native.bridge import _claude_setting_sources

    sources = _claude_setting_sources(list(argv))
    return ClaudeLaunchSelection(
        settings_layers=tuple(settings),
        mcp_config_tables=tuple(mcp_tables),
        strict_mcp_config=strict,
        setting_sources=tuple(sources) if sources is not None else None,
    )


def _plugin_dir_defines_servers(directory: str, launch_cwd: Path | None) -> bool:
    """Whether a plugin directory's own files define any MCP server.

    Skill-bundle directories carry skills and no servers, so their ``--plugin-dir``
    is harmless; one that declares servers changes the session's fleet. A relative
    directory resolves against the CLI process's working directory.
    """
    base = Path(directory)
    if not base.is_absolute():
        if launch_cwd is None:
            # Without the CLI's directory the plugin files cannot be located, and
            # they could define servers: answering "yes" makes the launch decline.
            return True
        base = launch_cwd / base
    from omnigent.harnesses.claude_native.caller_settings import _read_caller_settings

    for relpath in (".mcp.json", ".claude-plugin/plugin.json"):
        path = base / relpath
        if not path.exists():
            continue
        try:
            # A regular, bounded read: a FIFO or an oversized file cannot hold
            # the worker, and reads as a decline either way.
            data = json.loads(_read_caller_settings(path)[:_LAUNCH_VALUE_MAX_BYTES])
        except (OSError, ValueError, RecursionError):
            return True
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if isinstance(servers, Mapping) and servers:
            return True
    return False


class ClaudeSessionLaunch:
    """The Claude context a harness listing needs, or why it cannot be established."""

    def __init__(
        self,
        env: Mapping[str, str] | None,
        cwd: Path | None,
        *,
        declined: str | None = None,
        selection: ClaudeLaunchSelection | None = None,
    ) -> None:
        self.env = env
        self.cwd = cwd
        self.declined = declined
        self.selection = selection


def _session_claude_launch(
    terminal_registry: Any,
    harness: str | None,
    session_id: str,
    workspace: Path | None,
) -> ClaudeSessionLaunch:
    """Resolve the live Claude launch context; decline when it cannot be reproduced.

    The check must see exactly what the session's own CLI sees — its environment, its
    working directory, its argv — or it declines: a session whose launch context
    cannot be reproduced falls back to its normal poll.
    """
    if harness == "claude-sdk":
        # SDK sessions use a sandbox this check cannot reproduce.
        return ClaudeSessionLaunch(
            None, None, declined="sdk session containment is not reproduced"
        )
    if harness != "claude-native":
        return ClaudeSessionLaunch(None, None)
    # Read the live CLI's environment, cwd and argv from its process tree.
    if workspace is None:
        return ClaudeSessionLaunch(None, None, declined="unknown explicit workspace")
    if terminal_registry is None:
        return ClaudeSessionLaunch(None, None, declined="no terminal registry")
    instance = terminal_registry.get(session_id, "claude", "main")
    if instance is None:
        return ClaudeSessionLaunch(None, None, declined="no live claude terminal")
    if getattr(instance, "sandbox_policy", None) is not None:
        # The terminal launcher wraps the CLI's whole process tree, MCP children
        # included, in its sandbox; the check has no such boundary, so it declines.
        return ClaudeSessionLaunch(None, None, declined="sandboxed terminal")
    pane_pid = None
    try:
        pane_pid = instance.pane_pid_sync()
    except Exception:  # noqa: BLE001 — a dead pane only declines the check
        pane_pid = None
    cli_pid = _claude_cli_pid(pane_pid, _configured_claude_executables(workspace))
    if cli_pid is None:
        # No unique live Claude CLI belongs to this pane.
        return ClaudeSessionLaunch(None, None, declined="no single claude cli process")
    launch = _claude_cli_context(cli_pid)
    if launch is None:
        return ClaudeSessionLaunch(None, None, declined="launch selects its own MCP servers")
    if launch.cwd is None or launch.env is None:
        return ClaudeSessionLaunch(None, None, declined="unreadable claude cli process")
    return launch


def _session_codex_home(harness: str | None, session_id: str) -> Path | None:
    """The session's private ``CODEX_HOME``, when its harness is native Codex.

    The bridge reads the servers its launch materialized there; a session whose home
    has not launched yet resolves to none, and the bridge declines.
    """
    if harness != "codex-native":
        return None
    from omnigent.harnesses.codex_native.bridge import codex_home_for_bridge_dir
    from omnigent.runner.native.orchestration import codex_native_bridge_dir

    return codex_home_for_bridge_dir(codex_native_bridge_dir(session_id))


def _harness_request_source(body: _JsonObject) -> str | None:
    """The trigger source of a harness-tools request, or ``None`` for an ordinary one.

    Only a trigger check sends the field, so its presence selects the harness branch; an
    older runner reading the same body ignores it and lists the session's own tools.
    """
    request = body.get("harness_tools")
    if (
        isinstance(request, Mapping)
        and isinstance(request.get("source"), str)
        and request["source"]
    ):
        return request["source"]
    return None


def _trigger_check_request(body: _JsonObject) -> TriggerCheckRequest | None:
    """What a trigger check lets this reply carry, or ``None`` for an ordinary request.

    Only a check sends the field; the server decodes no check reply without the
    projection header, so an older runner's full reply is never read.
    """
    if "trigger_check" not in body:
        return None
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_REQUEST_FIELD,
        parse_trigger_check_request,
    )

    return parse_trigger_check_request(body.get(TRIGGER_CHECK_REQUEST_FIELD))


def _check_call_allowed(params: _JsonObject, check: TriggerCheckRequest) -> bool:
    """Whether a check's call names one of its declared tools, by its exact name."""
    from omnigent.server.scheduled.trigger_check import check_tool_allowed

    name = params.get("name")
    return isinstance(name, str) and check_tool_allowed(name, check.source, check.tools)


def _listing_response(
    schemas: list[Any],
    tool_names: list[str],
    failures: Any,
    check: TriggerCheckRequest | None,
) -> JSONResponse:
    """A tools listing; for a check, only its named tools of servers serving its source."""
    if check is None:
        return JSONResponse(
            content={
                "result": {"schemas": schemas, "tool_names": tool_names, "failures": failures}
            }
        )
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_PROJECTED_HEADER,
        check_tool_allowed,
    )

    kept = [
        schema
        for schema in schemas
        if isinstance(schema.get("name"), str)
        and check_tool_allowed(schema["name"], check.source, check.tools)
    ]
    return JSONResponse(
        content={
            "result": {
                "schemas": kept,
                "tool_names": [schema["name"] for schema in kept],
                "failures": failures,
            }
        },
        headers={TRIGGER_CHECK_PROJECTED_HEADER: "1"},
    )


async def _output_response(output: Any, check: TriggerCheckRequest | None) -> Response:
    """A tool call's output; for a check, only the reply fields its adapter reads.

    The selection and its encoding run off the loop, so a large tool output never
    reaches the server and the runner's loop never encodes it.
    """
    if check is None:
        return JSONResponse(content={"result": {"output": output}})
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_PROJECTED_HEADER,
        render_check_output,
    )

    body = await asyncio.to_thread(render_check_output, output, check.reply_fields)
    return Response(
        content=body,
        media_type="application/json",
        headers={TRIGGER_CHECK_PROJECTED_HEADER: "1"},
    )


async def _harness_mcp_execute(
    session_id: str,
    method: str,
    params: _JsonObject,
    source: str,
    session_harness_name: Callable[[str], str | None],
    session_explicit_workspace: Callable[
        [str], Coroutine[Any, Any, Path | UnknownSessionWorkspace | None]
    ],
    terminal_registry: Any,
    check: TriggerCheckRequest | None = None,
) -> Response:
    """List or call the session's harness-configured MCP servers, for a check only.

    The session's own harness and explicit workspace select the configuration, so a
    check never reaches servers another harness or another project's layers define —
    and a session whose workspace cannot be read declines rather than guess the
    runner's own directory. A listing that could not reach every matching server
    reports ``failures``, which the check reads as inconclusive and answers with its
    poll.
    """
    from omnigent.runner import harness_mcp
    from omnigent.runner.tool_dispatch import UNKNOWN_SESSION_WORKSPACE
    from omnigent.tools.mcp import McpElicitationRequired

    harness = session_harness_name(session_id)
    call_name = None
    if method == "tools/call":
        candidate_name = params.get("name")
        if isinstance(candidate_name, str) and candidate_name:
            call_name = candidate_name
        if (
            not isinstance(call_name, str)
            or not call_name
            or not call_name.startswith(harness_mcp.HARNESS_MCP_TOOL_PREFIX)
        ):
            return JSONResponse(
                status_code=200,
                content={"error": {"code": -32000, "message": f"Unknown tool: {call_name!r}"}},
            )
    raw_workspace = await session_explicit_workspace(session_id)
    workspace: Path | None = None
    if isinstance(raw_workspace, Path):
        workspace = raw_workspace
    elif raw_workspace == UNKNOWN_SESSION_WORKSPACE:
        # The session's stored workspace is unreadable: the runner's own directory is
        # another project, and its empty answer must never certify this one.
        return JSONResponse(
            status_code=200,
            content={
                "result": {
                    "schemas": [],
                    "tool_names": [],
                    "failures": {"session": "the session's workspace is unknown"},
                }
            },
        )
    cwd = workspace

    def _discover() -> tuple[Path | None, ClaudeSessionLaunch]:
        # Bounded synchronous discovery — a tmux pane read, a process-tree walk
        # and small procfs/settings reads — run off the runner's event loop so
        # it cannot delay unrelated runner work.
        return (
            _session_codex_home(harness, session_id),
            _session_claude_launch(terminal_registry, harness, session_id, cwd)
            if harness in ("claude-native", "claude-sdk")
            else ClaudeSessionLaunch(None, None),
        )

    codex_home, claude_launch = await asyncio.to_thread(_discover)
    if claude_launch.declined is not None:
        return JSONResponse(
            status_code=200,
            content={
                "result": {
                    "schemas": [],
                    "tool_names": [],
                    "failures": {"session": claude_launch.declined},
                }
            },
        )
    if claude_launch.cwd is not None:
        cwd = claude_launch.cwd
    claude_launch_env = claude_launch.env
    if method == "tools/list":
        try:
            schemas, failures = await harness_mcp.list_harness_tools(
                source,
                harness=harness,
                cwd=cwd,
                codex_home=codex_home,
                claude_launch_env=claude_launch_env,
                claude_selection=claude_launch.selection,
            )
        except Exception as exc:
            _logger.exception("Harness MCP listing for source %r failed", source)
            return JSONResponse(
                status_code=200,
                content={
                    "error": {
                        "code": -32000,
                        "message": _client_safe_error_detail(exc, context="harness MCP listing"),
                    }
                },
            )
        return _listing_response(schemas, [schema["name"] for schema in schemas], failures, check)
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(arguments, Mapping):
            return JSONResponse(
                status_code=200,
                content={"error": {"code": -32000, "message": f"Unknown tool: {name!r}"}},
            )
        try:
            assert call_name is not None
            output = await harness_mcp.call_harness_tool(
                source,
                call_name,
                arguments,
                harness=harness,
                cwd=cwd,
                codex_home=codex_home,
                claude_launch_env=claude_launch_env,
                claude_selection=claude_launch.selection,
            )
        except McpElicitationRequired:
            # A check never prompts, so a tool that needs input ends its check here.
            return JSONResponse(
                status_code=200,
                content={
                    "error": {
                        "code": -32000,
                        "message": f"Tool {name!r} requires input a check cannot provide",
                    }
                },
            )
        except Exception as exc:
            _logger.exception("Harness MCP dispatch failed for %s", name)
            return JSONResponse(
                status_code=200,
                content={
                    "error": {
                        "code": -32000,
                        "message": _client_safe_error_detail(exc, context="harness MCP dispatch"),
                    }
                },
            )
        return await _output_response(output, check)
    return JSONResponse(
        status_code=200,
        content={"error": {"code": -32601, "message": f"Method not found: {method!r}"}},
    )


def _get_runner_llm_client() -> LLMClient:
    """Return the runner-process LLM client, creating it on first use.

    The client is constructed from the runner process's environment
    variables, which include the Databricks credentials set up by the
    runner entry point. This is intentionally separate from the AP
    server's ``_get_llm_client()`` — the runner may have different
    (or more) credentials than the Omnigent server.

    :returns: A ``llms.Client`` instance bound to this runner process.
    """
    global _runner_llm_client
    if _runner_llm_client is None:
        from omnigent.llms import Client as LLMClient

        _runner_llm_client = LLMClient()
    return _runner_llm_client


def register_mcp_routes(
    app: FastAPI,
    *,
    _publish_event: Callable[[str, Mapping[str, object]], None],
    _recover_undrained_subagent_results: Callable[[str], Coroutine[Any, Any, None]],
    _resolve_conversation_id: Callable[[str], Coroutine[Any, Any, str | None]],
    _resolve_session_agent_spec_or_none: Callable[[str], Coroutine[Any, Any, AgentSpec | None]],
    _resolve_session_spec_entry: Callable[[str], Coroutine[Any, Any, _SpecEntry | None]],
    _session_agent_ids: dict[str, str],
    _session_async_tasks: dict[str, dict[str, tuple[asyncio.Task[str], asyncio.Event]]],
    _session_harness_name: Callable[[str], str | None],
    _session_inboxes: dict[str, asyncio.Queue[_JsonObject]],
    _session_runtime_cwd: Callable[[str], Coroutine[Any, Any, Path | None]],
    _session_explicit_workspace: Callable[
        [str], Coroutine[Any, Any, Path | UnknownSessionWorkspace | None]
    ],
    _session_spec_cache: dict[str, _SpecEntry | None],
    filesystem_registry: FilesystemRegistry | None,
    mcp_execution_registry: McpExecutionRegistry,
    mcp_manager: RunnerMcpManager | None,
    process_manager: HarnessProcessManager | None,
    resource_registry: SessionResourceRegistry,
    runner_workspace: Path | None,
    server_client: httpx.AsyncClient,
    spec_resolver: SpecResolver | None,
    terminal_registry: TerminalRegistry | None,
    wake_on_async_result: AsyncResultWake | None,
    request_compaction: Callable[[str], _JsonObject] | None = None,
) -> None:
    """Register ``/mcp/execute``, ``/v1/summarize``, and ``/v1/elicitations`` on *app*.

    The keyword arguments are the runner app's shared session state and helpers.
    """

    @app.post("/v1/sessions/{session_id}/mcp/execute")
    async def mcp_execute(session_id: str, request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(
                status_code=400,
                content={"error": {"code": -32700, "message": "Parse error: invalid JSON"}},
            )
        method: str = body.get("method") or ""
        params: _JsonObject = body.get("params") or {}

        check = _trigger_check_request(body)
        if check is not None and method == "tools/call" and not _check_call_allowed(params, check):
            # A check calls only the exact search tool it declared, on a server named for
            # its source; any other operation is refused before it runs.
            return JSONResponse(
                status_code=200,
                content={"error": {"code": -32000, "message": "Not a tool this check may call"}},
            )
        harness_source = _harness_request_source(body)
        if harness_source is not None:
            return await _harness_mcp_execute(
                session_id,
                method,
                params,
                harness_source,
                _session_harness_name,
                _session_explicit_workspace,
                terminal_registry,
                check,
            )

        raw_operation = body.get("_omnigent_operation")
        if method == "tools/call" and raw_operation is not None:
            operation = raw_operation if isinstance(raw_operation, dict) else {}
            operation_id = operation.get("id")
            operation_step = operation.get("step")
            if not (
                isinstance(operation_id, str)
                and 1 <= len(operation_id) <= 128
                and isinstance(operation_step, str)
                and 1 <= len(operation_step) <= 64
            ):
                return JSONResponse(
                    status_code=200,
                    content={
                        "error": {
                            "code": -32000,
                            "message": "Invalid runner MCP operation metadata",
                        }
                    },
                )

            nested_body = cast("_JsonObject", {**body, "_omnigent_operation": None})
            nested_body.pop("_omnigent_operation")

            async def _run_retained_mcp_execution() -> McpExecutionResult:
                nested_response = await mcp_execute(
                    session_id,
                    cast("Request", _BodyRequest(nested_body)),
                )
                nested_content = json.loads(bytes(nested_response.body))
                if not isinstance(nested_content, dict):
                    raise RuntimeError("Runner MCP execution returned a non-object response")
                return McpExecutionResult(
                    status_code=nested_response.status_code,
                    content=cast("_JsonObject", nested_content),
                )

            try:
                retained = await mcp_execution_registry.execute(
                    session_id=session_id,
                    operation_id=operation_id,
                    step=operation_step,
                    params=cast("_JsonObject", {"method": method, "params": params}),
                    run=_run_retained_mcp_execution,
                )
            except McpExecutionConflict as exc:
                return JSONResponse(
                    status_code=200,
                    content={"error": {"code": -32000, "message": str(exc)}},
                )
            return JSONResponse(status_code=retained.status_code, content=retained.content)

        if method == "tools/list":
            if mcp_manager is None:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "code": -32000,
                            "message": "Runner MCP manager not configured",
                        }
                    },
                )
            spec_entry = _session_spec_cache.get(session_id)
            spec = _unwrap_resolved_spec(spec_entry)
            if spec is None and spec_resolver is not None:
                spec = await _resolve_session_agent_spec_or_none(session_id)
            if spec is None:
                return JSONResponse(
                    status_code=200,
                    content={
                        "error": {
                            "code": -32000,
                            "message": f"No spec available for session {session_id!r}",
                        }
                    },
                )
            try:
                result = await mcp_manager.schemas_for(spec)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(
                    status_code=200,
                    content={
                        "error": {
                            "code": -32000,
                            "message": _client_safe_error_detail(exc, context="MCP tool dispatch"),
                        }
                    },
                )
            return _listing_response(
                result.schemas, list(result.tool_names), result.failures, check
            )

        if method == "tools/call":
            import json as _json

            from omnigent.runner.tool_dispatch import execute_tool

            tool_name = cast(str, params.get("name") or "")
            arguments = cast(_JsonObject, params.get("arguments") or {})
            input_responses = cast(_JsonObject | None, params.get("inputResponses"))
            request_state = cast(str | None, params.get("requestState"))
            if not tool_name:
                return JSONResponse(
                    status_code=200,
                    content={"error": {"code": -32000, "message": "Missing tool name"}},
                )

            if tool_name == "sys_read_inbox":
                # A scan that failed at initialization must not leave the
                # drain reporting an empty inbox; this is a no-op once done.
                await _recover_undrained_subagent_results(session_id)

            if "__" in tool_name:
                if mcp_manager is None:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "code": -32000,
                                "message": "Runner MCP manager not configured",
                            }
                        },
                    )
                spec_entry = _session_spec_cache.get(session_id)
                spec = _unwrap_resolved_spec(spec_entry)
                if spec is None and spec_resolver is not None:
                    spec = await _resolve_session_agent_spec_or_none(session_id)
                if spec is None:
                    return JSONResponse(
                        status_code=200,
                        content={
                            "error": {
                                "code": -32000,
                                "message": f"No spec available for session {session_id!r}",
                            }
                        },
                    )
                from omnigent.tools.mcp import McpElicitationRequired

                try:
                    if input_responses is not None:
                        route = mcp_manager._resolve_tool_route(spec, tool_name)
                        if route is None:
                            raise RuntimeError(
                                f"runner has no live MCP serving tool {tool_name!r}"
                            )
                        owning, bare_tool = route
                        if owning.connection is None:
                            raise RuntimeError(
                                f"runner has no live MCP serving tool {tool_name!r}"
                            )
                        output = await owning.connection.call_tool_with_elicitation(
                            bare_tool,
                            arguments,
                            input_responses=input_responses,
                            request_state=request_state,
                        )
                    else:
                        output = await mcp_manager.call_tool(
                            spec,
                            tool_name,
                            arguments,
                            session_id=session_id,
                        )
                except McpElicitationRequired as elicit:
                    return JSONResponse(
                        content={
                            "result": {
                                "input_required": {
                                    "inputRequests": elicit.input_requests,
                                    "requestState": elicit.request_state,
                                },
                            },
                        },
                    )
                except Exception as exc:
                    _logger.exception(
                        "MCP tool dispatch failed for %s",
                        tool_name,
                        extra={"session_id": session_id},
                    )
                    return JSONResponse(
                        status_code=200,
                        content={
                            "error": {
                                "code": -32000,
                                "message": _client_safe_error_detail(
                                    exc, context="MCP tool dispatch"
                                ),
                            }
                        },
                    )
            else:
                spec_entry = _session_spec_cache.get(session_id)
                spec_workdir = _resolved_workdir_for_spec(spec_entry, runner_workspace)
                spec = _unwrap_resolved_spec(spec_entry)
                if spec is None:
                    # Builtin tools require the session spec and its sandbox.
                    try:
                        resolved_entry = await _resolve_session_spec_entry(session_id)
                        spec_workdir = _resolved_workdir_for_spec(resolved_entry, runner_workspace)
                        spec = _unwrap_resolved_spec(resolved_entry)
                    except (OmnigentError, httpx.HTTPError, RuntimeError) as exc:
                        return JSONResponse(
                            status_code=200,
                            content={
                                "error": {
                                    "code": -32000,
                                    "message": _client_safe_error_detail(
                                        exc, context="builtin tool dispatch"
                                    ),
                                }
                            },
                        )
                    if spec is None:
                        return JSONResponse(
                            status_code=200,
                            content={
                                "error": {
                                    "code": -32000,
                                    "message": f"No spec available for session {session_id!r}",
                                }
                            },
                        )
                _agent_id_local = _session_agent_ids.get(session_id)

                def request_origin_compaction(target: str) -> _JsonObject:
                    if not mcp_execution_registry.current_operation_can_execute(target):
                        return {"error": "The requesting turn is no longer active."}
                    if request_compaction is None:
                        return {"error": "sys_session_compact is unavailable on this runner"}
                    return request_compaction(target)

                try:
                    dispatch_workspace = await _session_runtime_cwd(session_id)
                    output = await execute_tool(
                        tool_name=tool_name,
                        arguments=_json.dumps(arguments),
                        server_client=server_client,
                        terminal_registry=terminal_registry,
                        resource_registry=resource_registry,
                        agent_spec=spec,
                        conversation_id=session_id,
                        task_id=session_id,
                        agent_id=_agent_id_local,
                        agent_name=getattr(spec, "name", None),
                        runner_workspace=dispatch_workspace,
                        local_tool_workdir=spec_workdir,
                        mcp_manager=None,
                        session_inbox=_session_inboxes.get(session_id),
                        session_async_tasks=_session_async_tasks.get(session_id),
                        harness_client=None,
                        publish_event=_publish_event,
                        filesystem_registry=filesystem_registry,
                        effective_harness=_session_harness_name(session_id),
                        wake_on_async_result=wake_on_async_result,
                        request_compaction=request_origin_compaction,
                        session_workspace=await _session_explicit_workspace(session_id),
                    )
                except Exception as exc:
                    _logger.exception(
                        "MCP tool dispatch failed for %s",
                        tool_name,
                        extra={"session_id": session_id},
                    )
                    return JSONResponse(
                        status_code=200,
                        content={
                            "error": {
                                "code": -32000,
                                "message": _client_safe_error_detail(
                                    exc, context="MCP tool dispatch"
                                ),
                            }
                        },
                    )
            return await _output_response(output, check)

        return JSONResponse(
            status_code=200,
            content={"error": {"code": -32601, "message": f"Method not found: {method!r}"}},
        )

    def _resolve_summarize_connection(
        session_id: str,
        model: str,
    ) -> dict[str, str] | None:
        from omnigent.spec.types import ApiKeyAuth, DatabricksAuth, ProviderAuth

        spec_entry = _session_spec_cache.get(session_id)
        if spec_entry is None:
            return None
        spec = spec_entry.spec if hasattr(spec_entry, "spec") else spec_entry
        if spec is None:
            return None

        auth = getattr(spec.executor, "auth", None)

        if isinstance(auth, ProviderAuth):
            return _resolve_provider_connection(auth.name, model)

        if isinstance(auth, DatabricksAuth):
            return _resolve_databricks_connection(auth.profile, session_id)

        if isinstance(auth, ApiKeyAuth):
            conn: dict[str, str] = {"api_key": auth.api_key}
            if auth.base_url:
                conn["base_url"] = auth.base_url
            return conn

        _spec_has_legacy_profile = bool(
            spec.executor.profile or (spec.executor.config or {}).get("profile")
        )
        if auth is None and not _spec_has_legacy_profile:
            from omnigent.runtime.workflow import _load_global_auth

            global_auth = _load_global_auth()
            if isinstance(global_auth, DatabricksAuth):
                return _resolve_databricks_connection(global_auth.profile, session_id)
            if isinstance(global_auth, ApiKeyAuth):
                conn = {"api_key": global_auth.api_key}
                if global_auth.base_url:
                    conn["base_url"] = global_auth.base_url
                return conn

        if is_databricks_model_id(model):
            _db_profile = (
                spec.executor.profile or (spec.executor.config or {}).get("profile") or "DEFAULT"
            )
            return _resolve_databricks_connection(_db_profile, session_id)

        return None

    def _resolve_provider_connection(
        provider_name: str,
        model: str = "",
    ) -> dict[str, str] | None:
        try:
            from omnigent.onboarding.detected import effective_config_with_detected
            from omnigent.onboarding.provider_config import (
                load_config,
                load_providers,
            )

            config = load_config()
            providers = load_providers(effective_config_with_detected(config))
            entry = providers.get(provider_name)
            if entry is None:
                return None
            if entry.kind == "databricks" and entry.profile:
                return _resolve_databricks_connection(entry.profile, provider_name)
            _is_anthropic = model.startswith(("anthropic/", "claude"))
            _preferred = "anthropic" if _is_anthropic else "openai"
            _fallback = "openai" if _is_anthropic else "anthropic"
            family = entry.family(_preferred) or entry.family(_fallback)
            if family is None:
                return None
            conn: dict[str, str] = {}
            if family.api_key:
                conn["api_key"] = family.api_key
            if family.base_url:
                conn["base_url"] = family.base_url
            return conn or None
        except Exception:
            _logger.warning(
                "/v1/summarize: failed to resolve provider %r",
                provider_name,
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )
            return None

    def _resolve_databricks_connection(
        profile: str,
        context: str,
    ) -> dict[str, str] | None:
        from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

        try:
            creds = resolve_databricks_workspace(profile)
        except OSError:
            _logger.warning(
                "/v1/summarize: failed to resolve Databricks profile %r (context=%s)",
                profile,
                context,
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )
            return None
        return {
            "base_url": creds.host.rstrip("/") + "/serving-endpoints",
            "api_key": creds.token,
        }

    @app.post("/v1/summarize")
    async def summarize(request: Request) -> JSONResponse:
        body = await request.json()
        messages = body.get("messages")
        model = body.get("model")
        if not isinstance(messages, list) or not model:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'messages' (list) and 'model' (str) are required",
                    }
                },
            )
        connection: dict[str, str] | None = body.get("connection") or None
        if connection is None:
            session_id: str | None = body.get("session_id")
            if session_id is not None:
                connection = _resolve_summarize_connection(
                    session_id,
                    model,
                )
        llm_client = _get_runner_llm_client()
        resp = await llm_client.responses.create(
            model=model,
            input=build_summarization_input(messages),
            instructions=build_summarization_prompt(messages),
            tools=[],
            connection_params=connection,
        )
        summary_text = extract_summary_text(resp)
        import tiktoken

        bare = model.split("/", 1)[-1] if "/" in model else model
        try:
            enc = tiktoken.encoding_for_model(bare)
        except KeyError:
            enc = tiktoken.get_encoding("cl100k_base")
        token_count = len(enc.encode(summary_text))
        return JSONResponse(content={"text": summary_text, "token_count": token_count})

    @app.post("/v1/elicitations/{elicitation_id}")
    async def elicitation(elicitation_id: str, request: Request) -> Response:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={"error": "not_implemented", "detail": "Runner not configured"},
            )
        body = await request.json()
        response_id = body.get("response_id")
        if not response_id:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "response_id required in elicitation body",
                },
            )
        conv_id = await _resolve_conversation_id(response_id)
        if conv_id is None:
            return JSONResponse(
                status_code=404,
                content={"error": "not_found", "detail": f"Cannot resolve response {response_id}"},
            )
        try:
            client = await process_manager.get_client(conv_id, "any")
        except NoLiveHarnessError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "no_live_harness",
                    "detail": "no harness subprocess is running for this conversation",
                },
            )
        try:
            event_body = {
                "type": "approval",
                "elicitation_id": elicitation_id,
                "action": body.get("action"),
            }
            if body.get("content") is not None:
                event_body["content"] = body["content"]
            resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json=event_body,
                timeout=30.0,
            )
            return _forward_harness_response(resp)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={
                    "error": "elicitation_failed",
                    "detail": _client_safe_error_detail(exc, context="elicitation forward"),
                },
            )
