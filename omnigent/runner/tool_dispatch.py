"""Runner-local tool dispatch for intercepted action_required events.

Per designs/RUNNER_TOOL_DISPATCH.md, the runner dispatches most tools
locally and relays action_required events upstream UNCHANGED for
visibility (the executor emits ToolCallInProgress/ToolCallObserved for
the REPL but doesn't dispatch itself — it checks should_dispatch_locally
and skips).

Tool categories:
- _OS_ENV_TOOLS: execute through a runner-local OSEnvironment (sys_os_*)
- _REST_TOOLS: call server REST APIs (sys_call_async, sys_cancel_async)
- _FILE_TOOLS: call server file APIs (sys_files_upload, sys_files_list, sys_files_download)
- _TERMINAL_TOOLS: runner-local TerminalRegistry
- MCP tools: spec-defined; dispatched via RunnerMcpManager passed
  in by proxy_stream (designs/RUNNER_MCP.md). Not in the static
  allow-list because names vary per spec.
- Client-side tools: tunneled via REPL (deferred)
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import functools
import io
import json
import logging
import mimetypes
import os
import re
import stat
import tarfile
import tempfile
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, cast

from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY, MAX_PENDING_INPUTS
from omnigent.util.http_retry import jittered_retry_delay, wait_out_rate_limits
from omnigent.util.json_serialization import json_dumps_transport_safe
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.inner.os_env import OSEnvironment
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runner.resource_registry import SessionResourceRegistry, ToolEnvironmentLease
    from omnigent.runner.subagent_work import MessageSendHold
    from omnigent.runtime.filesystem_registry import FilesystemRegistry
    from omnigent.spec.types import AgentSpec, SkillSpec
    from omnigent.terminals.registry import TerminalRegistry

import httpx

from omnigent.debug_logging import runner_primary_session_id
from omnigent.entities.scheduled_task import (
    AGENT_REPORTED_REASON_MAX_CHARS,
    DEFAULT_AUTOMATION_PROJECT_NAME,
    create_uses_default_automation_project,
)
from omnigent.errors import ErrorCode
from omnigent.harness_aliases import (
    canonicalize_harness,
    is_native_harness,
    native_terminal_name,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.inner.async_utils import run_sync_cleanup
from omnigent.inner.executor import ToolCallStatus, classify_tool_result
from omnigent.models.model_override import (
    harness_supports_model_override,
    model_family_mismatch,
    normalize_model_for_provider,
    validate_model_override,
)
from omnigent.native.native_coding_agents import public_agent_name
from omnigent.policies.builtins.safety import scheduled_task_review_error
from omnigent.runner.bounded_queue import INBOX_CAP, bounded_put
from omnigent.runner.identity import AGENT_DOWNLOAD_TOOL_HEADER, ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.journal_tools import (
    JOURNAL_TOOL_NAMES,
    _is_unrouted,
    execute_journal_tool,
    read_server_info_response,
    server_session_triggers_enabled,
    server_workflows_enabled,
)
from omnigent.runner.session_instructions import latest_session_skills
from omnigent.runner.session_requests import remember_session_host
from omnigent.runner.space_tools import SPACE_TOOL_NAMES, execute_space_tool
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result, native_image_payload
from omnigent.session_host import normalize_session_id
from omnigent.spec.types import MEMORY_TOOL_NAMES
from omnigent.tools import ToolManager
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.browser_agent_tools import ADVANCED_BROWSER_TOOL_NAMES
from omnigent.tools.builtins._arguments import parse_json_object_arguments
from omnigent.tools.builtins.async_inbox import (
    SysCallAsyncTool,
    SysCancelAsyncTool,
    SysCancelTaskTool,
    SysReadInboxTool,
)
from omnigent.tools.builtins.browser import BROWSER_TOOL_NAMES
from omnigent.tools.builtins.download_file import DownloadFileTool
from omnigent.tools.builtins.list_comments import ListCommentsTool
from omnigent.tools.builtins.list_files import ListFilesTool
from omnigent.tools.builtins.os_env import (
    OS_ENV_TOOL_TYPES,
    SysOsEditTool,
    SysOsReadTool,
    SysOsShellTool,
    SysOsWriteTool,
)
from omnigent.tools.builtins.scheduled_run_report import SysScheduledRunReportTool
from omnigent.tools.builtins.scheduled_tasks import (
    canonical_scheduled_task_id,
    reminder_name,
    reminder_prompt,
    reminder_rrule,
    reminder_title,
    resolve_reminder_time,
)
from omnigent.tools.builtins.session_compact import SysSessionCompactTool
from omnigent.tools.builtins.session_message import (
    LEGACY_SESSION_MESSAGE_MAX_CHARS,
    SESSION_MESSAGE_MAX_CHARS,
    SysSessionMessageTool,
    peer_session_messaging_enabled,
)
from omnigent.tools.builtins.session_projects import (
    SysProjectListTool,
    SysProjectUpdateTool,
    SysSessionLinkPrTool,
    SysSessionUpdateTool,
)
from omnigent.tools.builtins.session_rename import SysSessionRenameTool
from omnigent.tools.builtins.spawn import (
    # Shared contract values with the in-process sys_session_* tools. Imported
    # (not duplicated) so the runner's REST-backed peek clamps to the same
    # bounds the LLM-facing tool schema advertises and tombstones with the
    # same marker the in-process close writes.
    _ACTIVITY_MAX_CHARS,
    _CLOSED_TITLE_INFIX,
    _HISTORY_DEFAULT_TAIL,
    _HISTORY_MAX_TOTAL_CHARS,
    _bound_history_content_chars,
    _clamp_history_content_chars,
    _clamp_history_offset_chars,
    _clamp_tail_items,
)
from omnigent.tools.builtins.sys_terminal import (
    SysTerminalCloseTool,
    SysTerminalLaunchTool,
    SysTerminalListTool,
    SysTerminalReadTool,
    SysTerminalSendTool,
)
from omnigent.tools.builtins.timer import (
    # Shared with the in-process tool and the server's timer route, so every
    # surface rejects the same arguments and honors one delay ceiling.
    resolve_durable_timer_min_seconds,
    validate_timer_set_args,
)
from omnigent.tools.builtins.ui import OpenFileRequest, UiOpenFileTool
from omnigent.tools.builtins.update_comment import UpdateCommentTool
from omnigent.tools.builtins.upload_file import (
    _OPEN_BENEATH_SUPPORTED,
    FACTORY_IMAGE_UPLOAD_TOOL,
    UploadFileTool,
    safe_open,
    safe_resolve,
)
from omnigent.util.reasoning_effort import validate_effort_for_harness
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    blocked_on_asks_person,
    is_session_closed,
    title_without_closed_marker,
)
from omnigent.util.session_list_cursor import is_private_session_list_cursor

_logger = logging.getLogger(__name__)

_EventPublisher = Callable[[str, _JsonObject], None]
# (session_id, handle_id, tool_name, status) once a background result is in the inbox,
# plus keyword ``created_by`` (the actor whose turn dispatched the task) when it is known.
AsyncResultWake = Callable[..., None]

# a runner-originated wake (background-task result,
# runner timer, late workflow answer) names the actor whose turn created the deferred work,
# so the server never attributes it to the session owner by default. "0" turns it off.
DEFERRED_WAKE_ACTOR_ENV_VAR = "OMNIGENT_DEFERRED_WAKE_ACTOR"


def deferred_wake_actor_enabled() -> bool:
    """Whether deferred runner wakes carry the actor responsible for them."""
    return os.environ.get(DEFERRED_WAKE_ACTOR_ENV_VAR, "1").strip() != "0"


class _UnsetLocalToolWorkdir:
    """Sentinel distinguishing legacy fallback from an explicit no-bundle root."""


_UNSET_LOCAL_TOOL_WORKDIR = _UnsetLocalToolWorkdir()


class UnknownSessionWorkspace:
    """Sentinel for a session whose workspace could not be read from the server."""


UNKNOWN_SESSION_WORKSPACE = UnknownSessionWorkspace()


class _DynamicCallable(Protocol):
    """Callable loaded from an agent spec's dotted Python path."""

    def __call__(self, **kwargs: object) -> object:
        raise NotImplementedError


class _AsyncDynamicCallable(Protocol):
    """Async callable loaded from an agent spec's dotted Python path."""

    def __call__(self, **kwargs: object) -> Awaitable[object]:
        raise NotImplementedError


def _string_object_dict(value: object) -> _JsonObject | None:
    """Return *value* as a string-keyed object mapping when valid."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _route_identifier(value: object, kind: str) -> str:
    """Keep one identifier in one URL segment, including legacy prefixed IDs."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError(f"{kind} id must contain only letters, digits, underscores or hyphens")
    return value


def _session_url(session_id: object) -> str:
    """Build a session URL from one identifier, retaining legacy prefixed ids."""
    return f"/v1/sessions/{_route_identifier(session_id, 'Session')}"


def _optional_string(value: object) -> str | None:
    """Return *value* when it is a string, otherwise ``None``."""
    return value if isinstance(value, str) else None


def _json_object_list(value: object) -> list[_JsonObject]:
    """Return the object entries from a JSON array."""
    if not isinstance(value, list):
        return []
    objects: list[_JsonObject] = []
    for entry in value:
        parsed = _string_object_dict(entry)
        if parsed is not None:
            objects.append(parsed)
    return objects


def _string_mapping(value: object) -> dict[str, str] | None:
    """Return the string entries from a mapping-like JSON object."""
    if not isinstance(value, dict):
        return None
    return {
        key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)
    }


_INBOX_OUTPUT_MAX_CHARS = 12000
_OS_ENV_SHELL_DEFAULT_TIMEOUT_S = 120.0
_RUNNER_EXECUTION_TIMEOUT_S = 7200.0
_SUBAGENT_POLICY_STATUSES = frozenset({"completed", "failed"})
_SUBAGENT_INBOX_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_SUBAGENT_POLICY_FAILURE_OUTPUT = "[Result suppressed by policy: policy evaluation failed]"
_SESSION_WRAPPER_LABEL_KEY = "omnigent.wrapper"
# Read budget for runner→server message-send POSTs that are gated at the
# recipient's REQUEST phase, which can PARK behind a human-approval ASK gate
# (e.g. session_cost_budget) for the deciding policy's ``ask_timeout``. Held at
# one day (86400s) — matching that default — so the send WAITS for the verdict
# instead of severing the parked gate at a short read timeout (a 30s cut
# previously fail-closed to DENY). Fast connect (30s) so an unreachable server
# still fails out promptly. Guarded by tests/test_ask_timeout_infinite.py.
_ASK_GATE_DELIVERY_READ_TIMEOUT_S: float = 86400.0
_ASK_GATE_DELIVERY_TIMEOUT = httpx.Timeout(_ASK_GATE_DELIVERY_READ_TIMEOUT_S, connect=30.0)
# A busy server can take over 30s to create a session, and giving up first may
# strand it with no safe retry. Managed sandboxes are provisioned after the
# response, so this covers only the server's own create work.
_SESSION_CREATE_READ_TIMEOUT_S = 120.0
_SESSION_CREATE_TIMEOUT = httpx.Timeout(30.0, read=_SESSION_CREATE_READ_TIMEOUT_S)
# A rate limiter refuses a create before the server takes it, so waiting out a short
# limit and re-sending can't make a second session. The waits stay within this budget.
_CREATE_RATE_LIMIT_BUDGET_S = 60.0
_create_retry_clock = time.monotonic
_create_retry_sleep = asyncio.sleep

# Read timeouts for the two MCP-proxy hops that carry a tool call back to the
# runner (runner → Omnigent server → runner). ``sys_os_shell`` accepts caller-provided
# timeouts, so these must sit above the runner's execution timeout rather than
# only above the 120-second shell default. Keep the outer hop larger so the
# AP→runner leg fails first with the more specific error when the proxy wedges.
MCP_PROXY_FORWARD_TIMEOUT_S = _RUNNER_EXECUTION_TIMEOUT_S + 30.0
MCP_PROXY_CALL_TIMEOUT_S = _RUNNER_EXECUTION_TIMEOUT_S + 60.0


@dataclass(frozen=True)
class _CancelAsyncToolResult:
    """
    Internal result for local async-task cancellation.

    :param output: Tool output string to return to the LLM.
    :param try_subagent_cancel: Whether no local async task matched,
        so ``sys_cancel_task`` should try the sub-agent work registry
        next.
    """

    output: str
    try_subagent_cancel: bool = False


@dataclass(frozen=True)
class _SubagentInboxEvaluation:
    """
    Result of delayed sub-agent output policy evaluation.

    :param payload: Payload safe to format for ``sys_read_inbox``.
        On fail-closed paths this contains a policy-failure sentinel
        instead of the raw child output.
    :param retry_original: Whether policy evaluation failed before
        producing a terminal verdict, so the original payload should
        be requeued for a future drain attempt.
    """

    payload: _JsonObject
    retry_original: bool = False


# ── Tool sets (Phase 0 reorganization) ─────────────────────
# Use class .name() methods where available for single-source-of-truth.

# Priority 5a: OS env tools — runner-local OSEnvironment-backed execution.
_OS_ENV_TOOLS = frozenset(tool_cls.name() for tool_cls in OS_ENV_TOOL_TYPES)

# Priority 5b: REST-backed tools — runner calls server REST APIs.
# (sys_call_async / sys_cancel_async moved to _ASYNC_INBOX_TOOLS)
_REST_TOOLS: frozenset[str] = frozenset()

# Priority 5c: File tools — runner calls the server's session file APIs.
_FILE_TOOLS = frozenset(
    {
        UploadFileTool.name(),
        ListFilesTool.name(),
        DownloadFileTool.name(),
        FACTORY_IMAGE_UPLOAD_TOOL,
    }
)

# Priority 5d: Terminal tools — runner-local TerminalRegistry.
_TERMINAL_TOOLS = frozenset(
    {
        SysTerminalLaunchTool.name(),
        SysTerminalSendTool.name(),
        SysTerminalReadTool.name(),
        SysTerminalListTool.name(),
        SysTerminalCloseTool.name(),
    }
)

# Priority 5e: Async inbox tools — runner-local, backed by
# per-session asyncio queues (SESSION_REARCHITECTURE Step 7).
_ASYNC_INBOX_TOOLS = frozenset(
    {
        SysCallAsyncTool.name(),
        SysReadInboxTool.name(),
        SysCancelAsyncTool.name(),
    }
)

# Priority 5f: Sub-agent tools. ``sys_session_send`` creates or
# continues child sessions. The read-only observability helpers
# (peek/list/close) dispatch via ``_SESSION_QUERY_TOOLS`` below.
_SUBAGENT_TOOLS = frozenset({"sys_session_send"})
_TURN_ACTOR_LABEL = "omnigent.turn_actor"

# Priority 5f.0a: Session-create write. ``sys_session_create`` spawns a
# child session (parent forced to the caller) from an existing agent_id
# via the JSON POST /v1/sessions create — same server-permission posture
# as _execute_subagent_tool.
_SESSION_CREATE_TOOLS = frozenset({"sys_session_create"})

# Priority 5f.0: Session query tools — peek/list/close/get_info/share. The
# runner has no in-process ConversationStore, so these read/mutate session
# state via the Omnigent server's existing REST endpoints (GET /items, GET
# /child_sessions, GET /sessions/{id}, PATCH /sessions/{id}, PUT
# /sessions/{id}/permissions) over server_client — same channel and security
# posture as _execute_subagent_tool / _execute_comment_tool.
_SESSION_QUERY_TOOLS = frozenset(
    {
        "sys_session_get_history",
        "sys_session_list",
        "sys_session_close",
        "sys_session_get_info",
        "sys_session_share",
        "sys_session_answer_question",
    }
)

_SESSION_SELF_WRITE_TOOLS = frozenset(
    {SysSessionRenameTool.name(), SysSessionCompactTool.name(), SysScheduledRunReportTool.name()}
)
# Project and session organizing proxy the sidebar's owner-gated REST endpoints.
_PROJECT_TOOLS = frozenset(
    {
        SysProjectListTool.name(),
        SysSessionLinkPrTool.name(),
        SysSessionUpdateTool.name(),
        SysProjectUpdateTool.name(),
    }
)
_UI_TOOLS = frozenset({UiOpenFileTool.name()})

# The title bound the rename tool advertises to the LLM — read once from the
# tool schema so the dispatcher can never drift from the published contract.
_SESSION_RENAME_TITLE_MAX_CHARS: int = SysSessionRenameTool().get_schema()["function"][
    "parameters"
]["properties"]["title"]["maxLength"]

# Grantee sentinel for public link access. Mirrors the
# server's RESERVED_USER_PUBLIC; only specs with
# ``agent_session_sharing: public`` may grant it (enforced in
# _session_share_via_rest — the server can't see the agent's sharing
# policy, so the runner is the gate).
_PUBLIC_USER_SENTINEL = "__public__"

# Spec ``agent_session_sharing:`` policy values
# (omnigent.spec.types.SharePolicy) that enable the sys_session_share
# tool. Compared as plain strings since SharePolicy is a str-enum;
# anything else (incl. "none"/absent) is off.
_SHARE_ENABLED_POLICIES = frozenset({"non-public", "public"})
_SHARE_PUBLIC_POLICY = "public"

# Priority 5f.1: web_fetch — translates the LLM-facing query/url
# arguments into a sys_session_send call against the built-in
# ``__web_researcher`` sub-agent, then reuses
# ``_execute_subagent_tool``.
_WEB_FETCH_TOOLS = frozenset({"web_fetch"})

# Priority 5f.1b: web_search — the first-party search builtin. Runner-local
# so non-OpenAI-harness web_search calls resolve to the spec's configured
# backend (google / perplexity / nimble) via WebSearchTool.invoke.
# (OpenAI Responses-compatible harnesses use the native web_search_preview
# passthrough and never reach this path.) Without this entry the call fell
# through to the spec-callable branch and errored "tool unavailable".
_WEB_SEARCH_TOOLS = frozenset({"web_search"})

# web_read — the bot-resistant single-URL fetch builtin. Runner-local (like
# web_search) so a wrapped harness's web_read call resolves to the spec's
# configured backend (nimble / firecrawl / jina) via WebReadTool.invoke.
_WEB_READ_TOOLS = frozenset({"web_read"})

# nimble_research — Nimble Agent API v2 research runs (start → poll → result).
# Runner-local so a non-OpenAI model's nimble_research call resolves to
# NimbleResearchTool.invoke, the same posture as web_search.
_NIMBLE_RESEARCH_TOOLS = frozenset({"nimble_research"})

# nimble_extract — Nimble Extract Templates (template run → structured JSON).
# Runner-local for the same reason.
_NIMBLE_EXTRACT_TOOLS = frozenset({"nimble_extract"})

# Hindsight long-term memory builtins. Runner-local (like web_search) so that a
# wrapped harness's (claude-sdk / codex / cursor / pi) tool call resolves to the
# spec-configured Hindsight tool via its ``invoke``. Without this entry the call
# falls through to the harness, which has no such tool, and silently no-ops.
_HINDSIGHT_TOOLS = frozenset({"hindsight_retain", "hindsight_recall", "hindsight_reflect"})

# Priority 5f.2: sys_list_models — runner-local because provider resolution
# reads the runner host's config/credentials, same as the spawn paths.
_LIST_MODELS_TOOLS = frozenset({"sys_list_models"})

# Priority 5g: Timer tools — saved and fired by the server as scheduled tasks.
_TIMER_TOOLS = frozenset({"sys_timer_set", "sys_timer_cancel"})
# Priority 5g.2: Session watcher tools — runner-local zero-LLM condition checks.
_WATCH_TOOLS = frozenset({"sys_watch_set", "sys_watch_cancel"})

# Priority 5f.3: sys_advise_models — server-side via MCP intercept;
# included in the tool surface only when smart routing is enabled.
_ADVISE_MODELS_TOOLS = frozenset({"sys_advise_models"})

# Priority 5h: Task lifecycle tools — runner-local sys_cancel_task.
# The only cancellable task ids visible to the LLM are async dispatches
# and sub-agent handles; observation happens through sys_read_inbox.
_TASK_LIFECYCLE_TOOLS = frozenset(
    {
        SysCancelTaskTool.name(),
    }
)

# Priority 5i: Skill tools — load_skill and read_skill_file.
# Dispatched locally in the runner so harness subprocesses can
# call them via the action_required → dispatch_tool_locally path.
_SKILL_TOOLS = frozenset({"load_skill", "read_skill_file"})

# Priority 5j: Comment tools — list_comments and update_comment.
# Auto-registered by ToolManager. The runner has no in-process
# CommentStore, so _execute_comment_tool uses server_client REST
# calls (GET/PATCH /v1/sessions/{id}/comments) instead.
_COMMENT_TOOLS = frozenset(
    {
        ListCommentsTool.name(),
        UpdateCommentTool.name(),
    }
)

# Priority 5k: Agent-management tools — sys_agent_get / sys_agent_download /
# sys_agent_list. The runner has no in-process AgentStore/ArtifactStore, so
# these proxy the Omnigent server's REST endpoints (GET /v1/sessions/{id}/agent,
# .../agent/contents, GET /v1/agents, GET /v1/sessions) over server_client.
# sys_agent_download returns a redacted bundle for READ callers and writes it into the
# agent's local os_env cwd so sys_os_* can read it; sys_agent_list also
# scans that cwd for locally-authored configs.
_AGENT_TOOLS = frozenset({"sys_agent_get", "sys_agent_download", "sys_agent_list"})

# Priority 5l: Policy management — sys_add_policy.
# The runner proxies the Omnigent server's session policy REST endpoint.
_POLICY_TOOLS = frozenset({"sys_add_policy", "sys_policy_registry"})

# Priority 5l.1: Scheduled-task management — the runner proxies the Omnigent
# server's /v1/scheduled-tasks REST endpoints (same posture as _POLICY_TOOLS).
# sys_reminder_set creates a one-time task that continues the calling session.
_SCHEDULED_TASK_TOOLS = frozenset(
    {
        "sys_scheduled_task_create",
        "sys_scheduled_task_list",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_reminder_set",
        "sys_trigger_subscription_update",
    }
)

# Priority 5l.2: The session journal — the runner proxies the server's
# /v1/sessions/{id}/journal routes (see omnigent/runner/journal_tools.py).
_JOURNAL_TOOLS = JOURNAL_TOOL_NAMES
# Spaces: the runner proxies the server's /v1/spaces routes
# (see omnigent/runner/space_tools.py). Registered when the server enables spaces.
_SPACE_TOOLS = SPACE_TOOL_NAMES
# Priority 5l.2: Owner Inbox — the runner proxies /v1/inbox/items. Registered
# only for agents that opt into ``tool_groups.user_inbox``.
_USER_INBOX_TOOLS = frozenset(
    {"sys_user_inbox_post", "sys_user_inbox_list", "sys_user_inbox_withdraw"}
)

# Priority 5l.3: Long-term memory — proxied to the server's /v1/memory routes, which
# decide whose memory it is. Proxy them only for memory-enabled specs; otherwise
# an agent's own tool may use these names.
_MEMORY_TOOLS = MEMORY_TOOL_NAMES


def _memory_tool_on(agent_spec: object, tool_name: str) -> bool:
    """Whether *tool_name* is one of *agent_spec*'s memory tools, so the name means memory."""
    if not getattr(getattr(agent_spec, "tool_groups", None), "memory", False):
        return False
    return tool_name != "memory_search" or bool(
        getattr(agent_spec, "memory_search_available", True)
    )


# Priority 5m: Embedded-browser tools.
# Runner dispatch POSTs a blocking action request to the server, which parks a
# Future + publishes ``browser.action_request`` on the session stream; the
# Omnigent desktop renderer claims and executes the action, then POSTs the
# result back. Execution lives HERE (not in Tool.invoke) because the browser
# protocol needs the runner's ``server_client`` and ``ToolContext`` carries
# none. See omnigent/tools/builtins/browser.py and browser_agent_tools.py.
_BROWSER_TOOLS = BROWSER_TOOL_NAMES | ADVANCED_BROWSER_TOOL_NAMES

# Runner-side outer HTTP read timeout for a browser action POST. The read
# budget (60s) MUST exceed the server-side browser-action await (30s) so the
# runner never severs the still-open POST before the server returns either the
# action result JSON or the clean timeout-error JSON. Fast connect (30s) so an
# unreachable server still fails promptly.
_BROWSER_ACTION_TIMEOUT = httpx.Timeout(60.0, connect=30.0)

# Returned as the tool output (HTTP 200 body, not an exception) when the server
# browser-action await elapses with no renderer result — a clear
# "is the session open?" message so the LLM gets a clean, actionable error.
_BROWSER_TIMEOUT_ERROR = (
    '{"error": "browser action timed out — is the session open in the Omnigent desktop app?"}'
)

# Builtin tools the claude-native / codex-native relay advertises to the
# real CLI, beyond the always-relayed ``sys_os_*`` family. Native harnesses
# ignore the harness ``tools`` list, so the relay is their ONLY tool
# surface; this set is the runner-/server-proxied builtin surface that
# rides through the Omnigent ``/mcp`` endpoint (comment, session read/write,
# async inbox, task lifecycle, agent-discovery, file, and terminal families —
# the same dispatch posture non-native harnesses get via
# ``request.tools``). ``sys_terminal_*`` inherits the spec gate for
# free: the relay only advertises names that ``ToolManager(spec)``
# actually registered, and terminal tools register only when the spec
# declares a non-empty ``terminals:`` block.
# ``sys_os_*`` is intentionally excluded: every native harness has its own
# shell and file tools, and a relayed copy would be a second route to the
# workspace that a same-uid caller holding the relay token could use.
_NATIVE_RELAY_BUILTIN_TOOLS = (
    {SysSessionMessageTool.name()}
    | _COMMENT_TOOLS
    | _SESSION_QUERY_TOOLS
    | _SESSION_SELF_WRITE_TOOLS
    | _PROJECT_TOOLS
    | _UI_TOOLS
    | _ASYNC_INBOX_TOOLS
    | _SUBAGENT_TOOLS
    | _LIST_MODELS_TOOLS
    | _ADVISE_MODELS_TOOLS
    | _SESSION_CREATE_TOOLS
    | _TASK_LIFECYCLE_TOOLS
    | _AGENT_TOOLS
    | _POLICY_TOOLS
    | _SCHEDULED_TASK_TOOLS
    | _JOURNAL_TOOLS
    | _SPACE_TOOLS
    | _USER_INBOX_TOOLS
    | _MEMORY_TOOLS
    | _TERMINAL_TOOLS
    # A timer's wake reaches a native session as a message does, and a saved one
    # outlives the CLI's own background waits.
    | _TIMER_TOOLS
    | _WATCH_TOOLS
    # ``browser_*`` must ride the native relay: the Omnigent desktop app
    # runs native (claude/codex/pi) sessions, which ignore ``request.tools``
    # and see ONLY this relay surface — without this union member the
    # feature is dead for its real target. The relay filters ToolManager's
    # schemas, so they appear unless the spec sets ``tool_groups.browser: false``.
    | _BROWSER_TOOLS
    # Memory builtins are relayed to native harnesses too — unlike web_search,
    # native harnesses have no built-in long-term memory of their own.
    | _HINDSIGHT_TOOLS
    # Skills ride the relay for the same reason memory does: ``load_skill`` is
    # what discovers host-scope skills (``.agents/skills`` and friends), and a
    # native session's only tool surface is this relay.
    | _SKILL_TOOLS
    # Session file tools reach only this session's file store, and uploads
    # only read files inside the session workspace.
    | _FILE_TOOLS
)


def strip_browser_tool_schemas(schemas: list[_JsonObject]) -> list[_JsonObject]:
    """Drop the ``browser_*`` tool schemas from a tool-schema list.

    Used for request-driven harnesses when the turn's dispatch says no
    renderer is subscribed to the session stream. Native harnesses use a
    session-scoped relay surface instead of the per-turn schema list, so they
    retain the browser tools and rely on the server's prompt failure path.
    Handles both the nested OpenAI shape
    (``{"function": {"name": ...}}``) and the flat relay shape
    (``{"name": ...}``).

    :param schemas: Tool schemas in either supported shape.
    :returns: The same list minus any ``browser_*`` entries.
    """
    return _strip_tool_schemas(schemas, _BROWSER_TOOLS)


async def shape_turn_browser_tools(
    schemas: list[_JsonObject],
    msg_body: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    agent_spec: object,
) -> list[_JsonObject]:
    """
    Fit a request-driven turn's spec tools to the browser that will perform them.

    Without a renderer subscribed to the session stream the browser tools are
    dropped; native harnesses ignore this per-turn list and keep their relay
    surface. An absent hint from an older server keeps them. When the session's
    host Chrome performs them, no renderer is needed and the schemas show what
    that Chrome performs. Request-supplied tools are the caller's and untouched.

    :param schemas: The turn's spec tool schemas.
    :param msg_body: The runner message for the turn.
    :param server_client: The runner's server client.
    :param agent_spec: The session's agent spec.
    :returns: The schemas the model may see this turn.
    """
    from omnigent.runner.chrome_browser_agent import HOST_CHROME_BROWSER_TOOLS
    from omnigent.runner.chrome_browser_agent_routing import host_chrome_browser_enabled
    from omnigent.tools.browser_agent_tools import filter_turn_browser_tools

    host_chrome = await host_chrome_browser_enabled(server_client, agent_spec)
    if msg_body.get("browser_renderer_available") is False and not host_chrome:
        schemas = strip_browser_tool_schemas(schemas)
    return filter_turn_browser_tools(
        schemas,
        msg_body,
        host_chrome_tools=HOST_CHROME_BROWSER_TOOLS if host_chrome else None,
    )


def filter_workflow_tool_schemas(
    schemas: list[_JsonObject], *, enabled: bool
) -> list[_JsonObject]:
    """Hide journal and workflow tools unless the server enables workflows."""
    return schemas if enabled else _strip_tool_schemas(schemas, _JOURNAL_TOOLS)


def _strip_tool_schemas(
    schemas: list[_JsonObject], names: set[str] | frozenset[str]
) -> list[_JsonObject]:
    kept: list[_JsonObject] = []
    for schema in schemas:
        name: object = schema.get("name")
        if not isinstance(name, str):
            function = _string_object_dict(schema.get("function"))
            name = function.get("name") if function is not None else None
        if isinstance(name, str) and name in names:
            continue
        kept.append(schema)
    return kept


def build_native_relay_tool_schemas(spec: AgentSpec | None) -> list[_JsonObject]:
    """Build the flat Omnigent tool surface for native harness bridges.

    Returns the same tool set the claude-native / codex-native relay advertises
    and that pi-native registers via ``pi.registerTool``: the spec-gated builtin
    surface (``_NATIVE_RELAY_BUILTIN_TOOLS`` — comment, session read/write,
    agent-discovery, policy, file, and terminal families). It never includes
    ``sys_os_*``: native harnesses use their own shell and file tools.

    Each entry is a flat ``{"name", "description", "parameters"}`` dict (the
    ``"function"`` sub-dict of an OpenAI tool schema), which is exactly what
    ``pi.registerTool`` and the claude-native relay both consume.

    :param spec: The session's resolved agent spec. ``None`` falls back to the
        always-on read/discovery surface, never opt-in tools such as the spawn
        writes or the session file tools, whose gates can't be evaluated
        without the spec. This mirrors the relay.
    :returns: Flat tool schemas for native bridges.
    """
    from omnigent.runtime import child_questions_stamp
    from omnigent.tools.builtins.agents import (
        SysAgentDownloadTool,
        SysAgentGetTool,
        SysAgentListTool,
    )
    from omnigent.tools.builtins.list_comments import ListCommentsTool
    from omnigent.tools.builtins.spawn import (
        SysSessionAnswerQuestionTool,
        SysSessionGetHistoryTool,
        SysSessionGetInfoTool,
        SysSessionListTool,
    )
    from omnigent.tools.builtins.update_comment import UpdateCommentTool

    schemas: list[_JsonObject] = []

    def _append(function_dict: _JsonObject) -> None:
        name = function_dict.get("name")
        if not isinstance(name, str):
            return
        description = function_dict.get("description")
        parameters = _string_object_dict(function_dict.get("parameters")) or {
            "type": "object",
            "properties": {},
        }
        schemas.append(
            {
                "name": name,
                "description": description if isinstance(description, str) else "",
                "parameters": parameters,
            }
        )

    if spec is not None:
        from omnigent.tools.manager import ToolManager

        for schema in ToolManager(spec, os_env_schema_only=True).get_tool_schemas():
            function = _string_object_dict(schema.get("function"))
            if function is None:
                continue
            name = function.get("name")
            if (
                isinstance(name, str)
                and name in _NATIVE_RELAY_BUILTIN_TOOLS
                and (name not in _MEMORY_TOOLS or _memory_tool_on(spec, name))
            ):
                _append(function)
    else:
        from omnigent.tools.builtins.policy import SysAddPolicyTool, SysPolicyRegistryTool

        for _cls in (
            ListCommentsTool,
            UpdateCommentTool,
            SysSessionListTool,
            SysSessionGetHistoryTool,
            SysSessionAnswerQuestionTool,
            SysSessionGetInfoTool,
            SysSessionCompactTool,
            SysSessionRenameTool,
            SysScheduledRunReportTool,
            SysSessionMessageTool,
            SysProjectListTool,
            SysSessionLinkPrTool,
            SysSessionUpdateTool,
            SysProjectUpdateTool,
            UiOpenFileTool,
            SysAgentGetTool,
            SysAgentListTool,
            SysAgentDownloadTool,
            SysAddPolicyTool,
            SysPolicyRegistryTool,
        ):
            if _cls is SysSessionMessageTool and not peer_session_messaging_enabled():
                continue
            if _cls is SysSessionAnswerQuestionTool and not child_questions_stamp():
                continue
            fallback_schema = _string_object_dict(_cls().get_schema())
            if fallback_schema is None:
                continue
            function = _string_object_dict(fallback_schema.get("function"))
            if function is not None:
                _append(function)

    return schemas


# sys_agent_list: locally-authored agent config YAMLs live under this
# subdirectory of the agent's os_env cwd, so the list tool can find them
# and the agent can read/edit them via sys_os_* (configs are authored with
# sys_os_write, e.g. following the ``build-omnigent`` skill).
_AGENT_CONFIG_SUBDIR = ".omnigent/agent-configs"

# Broad internal page size for discovery fan-out reads.
_AGENT_LIST_PAGE_LIMIT = 1000
# ``false`` is the widest JSON value ``runner_online`` can take, so sizing pages
# with it keeps the output budget valid after real values are filled in.
_RUNNER_ONLINE_SIZING_PLACEHOLDER = False
# Max concurrent ``GET /v1/runners/{id}/status`` lookups per ``sys_session_list``.
_RUNNER_STATUS_CONCURRENCY = 8
# ``sys_session_list`` ownership scopes, forwarded as ``GET /v1/sessions``'s
# ``visibility``. The default matches the UI sidebar: an agent reasoning over
# "its" sessions must not pick up sessions other users shared with the caller.
_SESSION_LIST_DEFAULT_VISIBILITY = "mine"
# Newest sessions ``sys_session_list`` returns when the agent passes no ``limit``.
_SESSION_LIST_DEFAULT_LIMIT = 50
# Most sessions one ``created_by_this_session`` or ``needs_user`` call scans before it
# returns a cursor.
_FILTERED_SESSIONS_SCAN_LIMIT = 5 * _AGENT_LIST_PAGE_LIMIT
# A failed turn older than this no longer counts as needing the user. Prompts have no
# age limit, since the ones that waited longest matter most.
_NEEDS_USER_FAILURE_MAX_AGE_S = 7 * 24 * 60 * 60
# Per ``needs_user`` call: sessions whose prompts are read, and prompts kept for each.
_NEEDS_USER_PROMPT_READS = 25
_NEEDS_USER_PROMPTS_PER_SESSION = 3
_NEEDS_USER_PROMPT_KEYS = ("elicitation_id", "prompt", "questions", "preview")
_NEEDS_USER_PROMPT_MAX_CHARS = 500
_SESSION_LIST_VISIBILITIES = ("mine", "shared", "all")

_DISCOVERY_LIST_MAX_LIMIT = 100
# Match the existing default ceiling for ``sys_os_shell`` output. Discovery
# tools stay below the same Omnigent-owned budget instead of guessing a
# harness-specific limit.
_DISCOVERY_LIST_OUTPUT_MAX_CHARS = 100_000
_DISCOVERY_CURSOR_MAX_CHARS = 40_000
_DISCOVERY_START = "start"
_DISCOVERY_AT = "at"
_DISCOVERY_END = "end"
_DiscoveryState = tuple[str, str | None]


def _discovery_list_window(
    args: _JsonObject,
    tool_name: str,
    page_sections: tuple[str, ...],
    filters: _JsonObject,
) -> tuple[int | None, dict[str, _DiscoveryState], bool] | str:
    """Validate discovery pagination and decode its opaque continuation cursor."""
    limit = args.get("limit")
    if "limit" in args and (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= _DISCOVERY_LIST_MAX_LIMIT
    ):
        return json.dumps(
            {
                "error": (
                    f"{tool_name}: 'limit' must be an integer between 1 and "
                    f"{_DISCOVERY_LIST_MAX_LIMIT}"
                )
            }
        )
    cursor = args.get("cursor")
    state: dict[str, _DiscoveryState] = dict.fromkeys(page_sections, (_DISCOVERY_START, None))
    if cursor is None:
        return cast(int | None, limit), state, False
    if not isinstance(cursor, str) or not cursor:
        return json.dumps({"error": f"{tool_name}: 'cursor' must be a non-empty string"})
    if len(cursor) > _DISCOVERY_CURSOR_MAX_CHARS:
        return json.dumps({"error": f"{tool_name}: pagination cursor is too long"})
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if not isinstance(payload, dict) or set(payload) != {"v", "tool", "filters", "sections"}:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("v") != 1:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("tool") != tool_name:
        return json.dumps({"error": f"{tool_name}: cursor was minted by a different tool"})
    if payload.get("filters") != filters:
        return json.dumps({"error": f"{tool_name}: cursor uses different filter arguments"})
    sections = payload.get("sections")
    if not isinstance(sections, dict) or set(sections) != set(page_sections):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    for name in state:
        value = sections.get(name)
        if not isinstance(value, list) or len(value) != 2:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        tag, position = value
        if tag in {_DISCOVERY_START, _DISCOVERY_END}:
            if position is not None:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        elif tag == _DISCOVERY_AT:
            if not isinstance(position, str) or not position:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        else:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        state[name] = (tag, cast(str | None, position))
    return cast(int | None, limit), state, True


def _encode_discovery_cursor(
    tool_name: str,
    filters: _JsonObject,
    state: dict[str, _DiscoveryState],
) -> str | None:
    """Serialize a discovery continuation cursor without exposing its shape."""
    payload = json.dumps(
        {
            "v": 1,
            "tool": tool_name,
            "filters": filters,
            "sections": {name: list(value) for name, value in state.items()},
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    cursor = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return cursor if len(cursor) <= _DISCOVERY_CURSOR_MAX_CHARS else None


@dataclass(frozen=True)
class _DiscoveryPage:
    """Rows and continuation state from one discovery source."""

    rows: list[_JsonObject]
    has_more: bool
    next_after: str | None = None
    failed: bool = False
    # Whether a trimmed page can resume mid-page, from the row id or row_positions.
    row_cursors: bool = False
    # Per-row positions to resume after, used instead of the row id when set.
    row_positions: tuple[str, ...] | None = None
    cursor_expired: bool = False


def _parse_discovery_page(body: object) -> _DiscoveryPage:
    """Validate the server envelope before trusting its continuation state."""
    if not isinstance(body, dict):
        return _DiscoveryPage([], False, failed=True)
    data = body.get("data")
    if not isinstance(data, list):
        return _DiscoveryPage([], False, failed=True)
    rows: list[_JsonObject] = []
    for row in data:
        if not isinstance(row, dict):
            return _DiscoveryPage([], False, failed=True)
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            return _DiscoveryPage([], False, failed=True)
        rows.append(row)
    has_more = body.get("has_more", False)
    last_id = body.get("last_id")
    if not isinstance(has_more, bool):
        return _DiscoveryPage([], False, failed=True)
    if last_id is not None and (not isinstance(last_id, str) or not last_id):
        return _DiscoveryPage([], False, failed=True)
    if has_more and last_id is None:
        return _DiscoveryPage([], False, failed=True)
    return _DiscoveryPage(rows, has_more, cast(str | None, last_id))


def _discovery_response_page(
    response: httpx.Response, *, sent_cursor: str | None
) -> _DiscoveryPage:
    """Distinguish expired positions from retryable discovery read failures."""
    try:
        body = response.json()
    except ValueError:
        return _DiscoveryPage([], False, failed=True)
    if response.status_code == 400 and isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("code") == ErrorCode.STALE_CURSOR:
            details = error.get("details")
            if (isinstance(details, dict) and details.get("private_cursor") is True) or (
                sent_cursor is not None and is_private_session_list_cursor(sent_cursor)
            ):
                return _DiscoveryPage([], False, cursor_expired=True)
    if response.status_code != 200:
        return _DiscoveryPage([], False, failed=True)
    return _parse_discovery_page(body)


def _bounded_discovery_result(
    sections: dict[str, list[_JsonObject]],
    *,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    source_pages: dict[str, _DiscoveryPage],
    page_sections: tuple[str, ...] | None = None,
    default_limit: int | None = None,
    tool_name: str,
    filters: _JsonObject,
) -> str:
    """Keep a small legacy result intact, otherwise return a fitting page.

    ``default_limit`` caps paged rows when the caller passes no ``limit``.
    """
    if any(page.cursor_expired for page in source_pages.values()):
        return json.dumps(
            {
                "error": (
                    f"{tool_name}: this listing's position expired; list again without a cursor."
                ),
                "code": ErrorCode.STALE_CURSOR,
            }
        )
    paged = page_sections or tuple(sections)
    complete = json.dumps(sections)
    if (
        limit is None
        and not continued
        and not any(page.failed for page in source_pages.values())
        and not any(page.has_more for page in source_pages.values())
        and (default_limit is None or all(len(sections[name]) <= default_limit for name in paged))
        and len(complete) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS
    ):
        return complete

    requested_limit = limit or default_limit or _DISCOVERY_LIST_MAX_LIMIT

    def _candidate(candidate_limit: int) -> str | None:
        page = dict(sections)
        has_more: dict[str, bool] = {}
        next_state = dict(cursor_state)
        for name in paged:
            rows = sections[name]
            page_rows = rows[:candidate_limit]
            page[name] = page_rows
            source_page = source_pages[name]
            if source_page.failed:
                # A failed read proves neither progress nor exhaustion. Keep
                # the incoming position so the continuation retries it.
                has_more[name] = True
                continue
            has_more[name] = len(rows) > candidate_limit or source_page.has_more
            if not has_more[name]:
                next_state[name] = (_DISCOVERY_END, None)
            elif page_rows and (
                name == "local_configs" or (source_page.row_cursors and len(page_rows) < len(rows))
            ):
                if name == "local_configs":
                    position = _optional_string(page_rows[-1].get("path"))
                elif source_page.row_positions is not None:
                    position = source_page.row_positions[len(page_rows) - 1]
                else:
                    identifier = "agent_id" if name == "builtins" else "session_id"
                    position = _optional_string(page_rows[-1].get(identifier))
                if position is not None:
                    next_state[name] = (_DISCOVERY_AT, position)
            elif source_page.next_after is not None:
                # The server's own cursor; it may be an opaque page token.
                next_state[name] = (_DISCOVERY_AT, source_page.next_after)
        metadata: dict[str, object] = {
            "limit": candidate_limit,
            "has_more": has_more,
        }
        if any(has_more.values()):
            cursor = _encode_discovery_cursor(tool_name, filters, next_state)
            if cursor is None:
                return None
            metadata["next_cursor"] = cursor
        return json.dumps({**page, "page": metadata})

    # Cursor size depends on the last returned row, so serialized page size is
    # not monotonic in the row limit. Check the bounded public range directly.
    for candidate_limit in range(requested_limit, 0, -1):
        candidate = _candidate(candidate_limit)
        if candidate is not None and len(candidate) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
            return candidate

    empty_page = _candidate(0)
    if empty_page is None:
        return json.dumps(
            {
                "error": (
                    f"Discovery continuation exceeds the {_DISCOVERY_CURSOR_MAX_CHARS}-character "
                    "cursor limit."
                )
            }
        )
    if len(empty_page) > _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
        kind = "fixed_section"
        oversized_sections = [
            name for name, rows in sections.items() if name not in paged and rows
        ]
    else:
        kind = "paginated_row"
        oversized_sections = [name for name in paged if sections[name]]
    return json.dumps(
        {
            "error": (
                f"Discovery result exceeds the {_DISCOVERY_LIST_OUTPUT_MAX_CHARS}-character "
                "output limit even at the smallest page."
            ),
            "page": {"has_more": {name: source_pages[name].has_more for name in paged}},
            "oversized": {"kind": kind, "sections": oversized_sections},
        }
    )


_DiscoveryFetch = Callable[
    [int | None],
    Awaitable[tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]],
]


async def _fitted_discovery_result(
    fetch: _DiscoveryFetch,
    *,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    tool_name: str,
    filters: _JsonObject,
    page_sections: tuple[str, ...] | None = None,
    default_limit: int | None = None,
) -> str:
    """
    Build :func:`_bounded_discovery_result`, refetching server pages it trims.

    A server cursor marks the end of the page it was issued with. When the
    output budget keeps only part of a page whose rows are not valid cursors,
    the sources are read again at the kept size so the continuation can resume
    from the server's cursor without skipping rows.

    :param fetch: Reads every source, given a per-source row limit or ``None``
        for the caller's default, and returns ``(sections, source_pages)``.
    :param limit: The caller's ``limit`` argument, if any.
    :param cursor_state: Continuation positions decoded from the caller's cursor.
    :param continued: Whether the caller passed a cursor.
    :param tool_name: The tool the cursor belongs to, e.g. ``"sys_session_list"``.
    :param filters: The filter arguments the cursor is bound to.
    :param page_sections: The sections that page; every section when omitted.
    :param default_limit: Row cap when the caller passes no ``limit``.
    :returns: The serialized tool result.
    """
    source_limit: int | None = None
    while True:
        sections, source_pages = await fetch(source_limit)
        result = _bounded_discovery_result(
            sections,
            # A refetched page keeps the size it was read at.
            limit=limit if source_limit is None else source_limit,
            cursor_state=cursor_state,
            continued=continued,
            source_pages=source_pages,
            page_sections=page_sections,
            default_limit=default_limit,
            tool_name=tool_name,
            filters=filters,
        )
        page = json.loads(result).get("page")
        kept = page.get("limit") if isinstance(page, dict) else None
        if not isinstance(kept, int) or not any(
            len(sections[name]) > kept
            for name, source_page in source_pages.items()
            if not source_page.row_cursors and not source_page.failed
        ):
            return result
        if source_limit is not None and kept >= source_limit:
            # The server ignored the smaller limit, so its cursor can't follow the kept rows.
            return json.dumps(
                {"error": f"{tool_name}: the server returned more rows than requested"}
            )
        source_limit = kept


# Union of all locally-dispatched tools.
_ALL_LOCAL_TOOLS = (
    {SysSessionMessageTool.name()}
    | _OS_ENV_TOOLS
    | _REST_TOOLS
    | _FILE_TOOLS
    | _TERMINAL_TOOLS
    | _ASYNC_INBOX_TOOLS
    | _SUBAGENT_TOOLS
    | _LIST_MODELS_TOOLS
    | _ADVISE_MODELS_TOOLS
    | _SESSION_CREATE_TOOLS
    | _SESSION_QUERY_TOOLS
    | _SESSION_SELF_WRITE_TOOLS
    | _PROJECT_TOOLS
    | _UI_TOOLS
    | _WEB_FETCH_TOOLS
    | _WEB_SEARCH_TOOLS
    | _WEB_READ_TOOLS
    | _NIMBLE_RESEARCH_TOOLS
    | _NIMBLE_EXTRACT_TOOLS
    | _HINDSIGHT_TOOLS
    | _TIMER_TOOLS
    | _WATCH_TOOLS
    | _TASK_LIFECYCLE_TOOLS
    | _SKILL_TOOLS
    | _COMMENT_TOOLS
    | _AGENT_TOOLS
    | _POLICY_TOOLS
    | _SCHEDULED_TASK_TOOLS
    | _JOURNAL_TOOLS
    | _SPACE_TOOLS
    | _USER_INBOX_TOOLS
    | _MEMORY_TOOLS
)
_PLACEHOLDER_CWDS = (None, "", ".", "./")


def _event_item(event: _JsonObject) -> _JsonObject:
    """Return an event's item object, or an empty object when malformed."""
    return _string_object_dict(event.get("item")) or {}


def is_action_required(event: _JsonObject) -> bool:
    """Check if an SSE event is an action_required tool call."""
    if event.get("type") != "response.output_item.done":
        return False
    item = _event_item(event)
    return item.get("type") == "function_call" and item.get("status") == "action_required"


def get_tool_name(event: _JsonObject) -> str:
    """Extract the tool name from an action_required event."""
    name = _event_item(event).get("name")
    return name if isinstance(name, str) else ""


def get_call_id(event: _JsonObject) -> str:
    """Extract the call_id from an action_required event."""
    call_id = _event_item(event).get("call_id")
    return call_id if isinstance(call_id, str) else ""


def get_item_id(event: _JsonObject) -> str:
    """Extract the output item ID of an action_required event, ``""`` when it has none.

    The harness mints it once per tool invocation, so it tells apart two invocations
    that share a call ID (a harness can derive call IDs from the call's content), while a
    redelivered event keeps it.
    """
    item_id = _event_item(event).get("id")
    return item_id if isinstance(item_id, str) else ""


def get_arguments(event: _JsonObject) -> str:
    """Extract the arguments JSON string from an action_required event."""
    arguments = _event_item(event).get("arguments")
    return arguments if isinstance(arguments, str) else "{}"


def should_dispatch_locally(tool_name: str, agent_spec: object = None) -> bool:
    """Return True if this tool should be dispatched by the runner locally.

    Used by BOTH the runner's proxy_stream (to decide whether to
    dispatch) AND the server-side executor (to skip its own dispatch
    for tools the runner already handled). The executor imports this
    function directly — Phase 5 of RUNNER_TOOL_DISPATCH.md.

    :param tool_name: The tool the model called.
    :param agent_spec: The session's spec, if known. The memory tool names
        count only when it has memory on.
    """
    if tool_name in _MEMORY_TOOLS:
        return _memory_tool_on(agent_spec, tool_name)
    return tool_name in _ALL_LOCAL_TOOLS


# Granted tool names per live AgentSpec, effective harness, and server tool stamps,
# keyed by ``id(spec)`` because AgentSpec is an unhashable dataclass. The weakref
# guards against id reuse after the spec is garbage-collected. The routing answer
# and child-question answers are part of the key, so a flip is seen
# on the next call without clearing the cache.
_granted_tool_names_cache: dict[
    tuple[int, str | None, bool, bool], tuple[weakref.ref[AgentSpec], frozenset[str]]
] = {}
_GRANTED_TOOL_NAMES_CACHE_MAX = 256


def _effective_harness_name(agent_spec: AgentSpec, effective_harness: str | None) -> str | None:
    """Return the canonical harness a session actually runs.

    The session's override outranks the spec: a spec declaring ``claude-sdk``
    can run ``claude-native`` (and the reverse) when the server pinned a
    harness at session create or Smart Routing picked one.

    :param agent_spec: The session's resolved agent spec.
    :param effective_harness: The session's harness override, or ``None`` when
        the caller doesn't know it and the spec's declaration stands.
    :returns: Canonical harness id, e.g. ``"claude-native"``, or ``None``.
    """
    raw = (
        effective_harness or agent_spec.executor.config.get("harness") or agent_spec.executor.type
    )
    if not isinstance(raw, str) or not raw:
        return None
    return canonicalize_harness(raw) or raw


def _granted_tool_names(agent_spec: AgentSpec, harness: str | None = None) -> frozenset[str]:
    """Return the non-MCP tool surface advertised for *agent_spec* on *harness*.

    Mirrors advertisement: the names ``ToolManager`` registers and spec-local
    tools by declared name (no workdir load needed). A native harness gets no
    ``sys_os_*`` even when the spec declares ``os_env``, matching its relay (see
    :func:`build_native_relay_tool_schemas`), so ``sys_call_async`` or
    ``execute_tool`` can't reach a shell the relay withholds. MCP tools are
    runner-owned and resolved by the MCP manager, never by this set.

    :param agent_spec: The session's resolved agent spec.
    :param harness: Canonical harness the session runs, from
        :func:`_effective_harness_name`. Only the native/non-native split
        matters here.
    :raises Exception: Propagates ``ToolManager`` construction failures so
        callers can fail closed instead of guessing at the surface.
    """
    from omnigent.runtime import child_questions_stamp, routing_stamp

    cache_key = (id(agent_spec), harness, routing_stamp(), child_questions_stamp())
    cached = _granted_tool_names_cache.get(cache_key)
    if cached is not None and cached[0]() is agent_spec:
        return cached[1]
    manager = ToolManager(agent_spec, os_env_schema_only=True)
    try:
        names = set(manager.get_tool_names())
    finally:
        manager.shutdown()
    names.update(info.name for info in agent_spec.local_tools)
    if is_native_harness(harness):
        names.difference_update(_OS_ENV_TOOLS)
    granted = frozenset(names)
    if len(_granted_tool_names_cache) >= _GRANTED_TOOL_NAMES_CACHE_MAX:
        _granted_tool_names_cache.clear()
    _granted_tool_names_cache[cache_key] = (weakref.ref(agent_spec), granted)
    return granted


def _ungranted_tool_reason(
    tool_name: str,
    agent_spec: AgentSpec | None,
    effective_harness: str | None = None,
) -> str | None:
    """Return why *tool_name* is refused for *agent_spec*, or ``None`` if allowed.

    The check is skipped when no granted surface is known: ``agent_spec`` is
    ``None`` (spec-less dispatch paths) or is not a real :class:`AgentSpec`
    (partial stand-ins cannot build a ``ToolManager``). A spec-less dispatch
    still refuses the session file tools: they are opt-in, and the
    ``tool_groups.files`` that turns them on is in the missing spec. Fails
    closed when the surface exists but cannot be computed.

    :param tool_name: Tool the caller wants to dispatch, e.g. ``"sys_os_shell"``.
    :param agent_spec: The session's resolved agent spec, or ``None``.
    :param effective_harness: The session's harness override, so a session
        running a harness its spec never declared is judged on the surface it
        was actually advertised. ``None`` falls back to the spec.
    """
    from omnigent.spec.types import AgentSpec as _AgentSpec

    if tool_name == "sys_session_answer_question":
        from omnigent.runtime import child_questions_stamp

        if not child_questions_stamp():
            return "Child question answers are not enabled by the server"
    if agent_spec is None and tool_name in _FILE_TOOLS:
        return (
            f"tool {tool_name!r} is not enabled: the agent spec is unavailable, "
            "so its tool_groups.files setting can't be checked"
        )
    if not isinstance(agent_spec, _AgentSpec):
        return None
    try:
        granted = _granted_tool_names(
            agent_spec, _effective_harness_name(agent_spec, effective_harness)
        )
    except Exception as exc:
        _logger.exception("granted tool surface unavailable for %s", tool_name)
        return (
            f"tool {tool_name!r} is not enabled: the agent's granted tool surface "
            f"could not be resolved ({type(exc).__name__}: {exc})"
        )
    if tool_name in granted:
        return None
    return (
        f"tool {tool_name!r} is not enabled for this agent "
        f"(not in the agent spec's registered tool surface)"
    )


def _is_spec_local_python_tool(tool_name: str, agent_spec: AgentSpec | None) -> bool:
    local_tools = agent_spec.local_tools if agent_spec is not None else []
    return any(
        getattr(info, "name", None) == tool_name
        and getattr(info, "language", None) == "python"
        and getattr(info, "path", None)
        for info in local_tools
    )


async def _execute_local_python_tool(
    tool_name: str,
    args: str,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    runner_workspace: Path | None,
    local_tool_workdir: Path | None,
    caller_user_id: str | None,
) -> str:
    if agent_spec is None:
        return f"Error: {tool_name} not in local dispatch table (no agent spec)"
    manager = ToolManager(agent_spec, workdir=local_tool_workdir)
    try:
        ctx = ToolContext(
            task_id=task_id or conversation_id or "runner-local-tool",
            agent_id=agent_id or agent_spec.name or "runner-agent",
            workspace=runner_workspace,
            conversation_id=conversation_id,
            caller_user_id=caller_user_id,
        )
        return await asyncio.to_thread(manager.call_tool, tool_name, args, ctx)
    except Exception as exc:
        _logger.exception(
            "runner local Python tool dispatch failed for %s",
            tool_name,
            extra={"session_id": conversation_id},
        )
        return f"Error: {type(exc).__name__}: {exc}"
    finally:
        manager.shutdown()


# Cache of resolved callables keyed by dotted path. Avoids
# re-importing on every invocation of the same tool.
_callable_cache: dict[str, _DynamicCallable] = {}


def _resolve_spec_callable(
    tool_name: str,
    agent_spec: AgentSpec | None,
) -> _DynamicCallable | str:
    """
    Look up a custom callable tool in the agent spec and resolve it.

    Returns the callable on success, or an error string on failure.
    Caches resolved callables in :data:`_callable_cache` so
    repeated invocations of the same tool skip the import.

    :param tool_name: Tool name from the LLM, e.g. ``"echo"``.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available.
    :returns: The resolved callable, or an error string if the
        tool is not found or the import fails.
    """
    import importlib

    if agent_spec is None:
        return f"Error: {tool_name} not in local dispatch table (no agent spec)"
    local_tools = agent_spec.local_tools or []
    tool_info = next((lt for lt in local_tools if lt.name == tool_name), None)
    if tool_info is None or not tool_info.path:
        return f"Error: {tool_name} not in local dispatch table"
    dotted_path = tool_info.path
    cached = _callable_cache.get(dotted_path)
    if cached is not None:
        return cached
    module_name, _, attr_name = dotted_path.rpartition(".")
    if not module_name or not attr_name:
        return f"Error: {tool_name} has invalid callable path {dotted_path!r}"
    mod = importlib.import_module(module_name)
    fn = getattr(mod, attr_name, None)
    if not callable(fn):
        return f"Error: {tool_name}: module {module_name!r} has no attribute {attr_name!r}"
    resolved = cast("_DynamicCallable", fn)
    _callable_cache[dotted_path] = resolved
    return resolved


async def _execute_spec_callable_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Execute a custom callable tool defined in the agent spec YAML.

    Resolves the dotted Python path via :func:`_resolve_spec_callable`,
    then calls the function with the LLM's arguments as kwargs.
    Sync callables run in a worker thread via ``asyncio.to_thread``
    to avoid blocking the event loop.

    :param tool_name: Tool name from the LLM, e.g. ``"echo"``.
    :param args: Parsed argument dict from the LLM.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available (returns an error string).
    :returns: Tool output as a string, or an error message.
    """
    resolved = _resolve_spec_callable(tool_name, agent_spec)
    if isinstance(resolved, str):
        return resolved
    if asyncio.iscoroutinefunction(resolved):
        async_callable = cast("_AsyncDynamicCallable", resolved)
        result = await async_callable(**args)
    else:
        result = await asyncio.to_thread(resolved, **args)
    return str(result) if result is not None else ""


# ── Unity Catalog function dispatch ───────────────────────────
#
# UC function tools are declared with ``catalog_path:`` in the YAML
# and executed via the Databricks SQL Statement Execution API.


def _is_uc_function_tool(
    tool_name: str,
    agent_spec: AgentSpec | None,
) -> bool:
    """
    Check whether *tool_name* is a UC function tool in the spec.

    :param tool_name: Tool name from the LLM, e.g.
        ``"classify_text"``.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available.
    :returns: ``True`` if the tool is a
        :attr:`ToolRuntime.UC_FUNCTION` tool.
    """
    if agent_spec is None:
        return False
    local_tools = agent_spec.local_tools
    from omnigent.spec.types import ToolRuntime

    return any(
        lt.name == tool_name and lt.runtime == ToolRuntime.UC_FUNCTION for lt in local_tools
    )


def _resolve_uc_profile(agent_spec: AgentSpec) -> str | None:
    """
    Extract the Databricks profile from the agent spec's executor
    auth configuration.

    Checks ``executor.auth`` (preferred) then falls back to
    ``executor.profile`` (deprecated) and finally
    ``executor.config["profile"]`` (compat bridge).

    :param agent_spec: The session's :class:`AgentSpec`.
    :returns: The profile name, e.g. ``"oss"``, or ``None`` for
        SDK default resolution.
    """
    executor = agent_spec.executor
    # Preferred: executor.auth.profile (DatabricksAuth).
    auth = executor.auth
    auth_profile = getattr(auth, "profile", None)
    if isinstance(auth_profile, str) and auth_profile:
        return auth_profile
    # Deprecated: executor.profile.
    if executor.profile:
        return executor.profile
    # Compat bridge: executor.config["profile"].
    config = _string_object_dict(getattr(executor, "config", None))
    if config is None:
        return None
    profile = config.get("profile")
    return profile if isinstance(profile, str) and profile else None


async def _execute_uc_function_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Execute a Unity Catalog function tool and return the output
    string.

    Resolves the ``catalog_path`` from the spec's ``local_tools``,
    extracts the Databricks profile and warehouse ID from the
    executor config, then delegates to
    :func:`omnigent.runner.uc_function.execute_uc_function`.

    :param tool_name: Tool name from the LLM, e.g.
        ``"classify_text"``.
    :param args: Parsed argument dict from the LLM.
    :param agent_spec: The session's :class:`AgentSpec`. Must not
        be ``None`` (caller checks via :func:`_is_uc_function_tool`
        first).
    :returns: Tool output as a string, or an error message.
    """
    from omnigent.runner.uc_function import execute_uc_function

    if agent_spec is None:
        return f"Error: {tool_name} is not a UC function tool"
    local_tools = agent_spec.local_tools
    tool_info = next((lt for lt in local_tools if lt.name == tool_name), None)
    if tool_info is None or tool_info.catalog_path is None:
        return f"Error: {tool_name} is not a UC function tool"

    profile = _resolve_uc_profile(agent_spec)
    warehouse_id = getattr(tool_info, "warehouse_id", None)

    return await execute_uc_function(
        catalog_path=tool_info.catalog_path,
        args=args,
        profile=profile,
        warehouse_id=warehouse_id,
    )


@dataclass(frozen=True)
class _SubagentLabel:
    """
    Human-facing identity fields for a child session.

    :param agent: Sub-agent tool name, e.g. ``"claude"``. ``None`` means the
        server row did not include a valid tool name.
    :param title: Child session title, e.g. ``"issue-1756"``. ``None`` means
        the server row did not include a valid session title.
    """

    agent: str | None
    title: str | None


def _subagent_label(child: _JsonObject) -> _SubagentLabel:
    """
    Extract child identity fields from a child-session summary.

    :param child: One object from
        ``GET /v1/sessions/{parent}/child_sessions``, e.g.
        ``{"tool": "claude", "session_name": "issue-1"}``.
    :returns: Named child identity fields.
    """
    agent = child.get("tool")
    title = child.get("session_name")
    return _SubagentLabel(
        agent=agent if isinstance(agent, str) and agent else None,
        title=title if isinstance(title, str) and title else None,
    )


def _session_wrapper_label(session_payload: _JsonObject) -> str | None:
    """
    Extract the native terminal wrapper label from a session payload.

    :param session_payload: Session or child-session payload, e.g.
        ``{"labels": {"omnigent.wrapper": "codex-native-ui"}}``.
    :returns: Wrapper label value, or ``None`` when absent.
    """
    labels = _string_object_dict(session_payload.get("labels"))
    if labels is None:
        return None
    wrapper = labels.get(_SESSION_WRAPPER_LABEL_KEY)
    return wrapper if isinstance(wrapper, str) and wrapper else None


def _publish_child_launching_update(
    *,
    parent_session_id: str,
    child_session_id: str,
    title: str,
    tool: str,
    session_name: str,
    publish_event: _EventPublisher | None,
) -> None:
    """
    Publish the honest pre-start child state to the parent stream.

    The child session exists at this point, but no child runtime has emitted
    a busy edge yet. Surfacing ``launching`` prevents the UI/orchestrator from
    mistaking session bookkeeping for a running worker.
    """
    event: _JsonObject = {
        "type": "session.child_session.updated",
        "conversation_id": parent_session_id,
        "child_session_id": child_session_id,
        "child": {
            "id": child_session_id,
            "title": title,
            "tool": tool,
            "session_name": session_name,
            "busy": False,
            "current_task_status": "launching",
        },
    }
    if publish_event is not None:
        publish_event(parent_session_id, event)
        return
    from omnigent.runtime import session_stream

    session_stream.publish(parent_session_id, event)


async def _list_child_sessions(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    limit: int = 100,
    tool: str | None = None,
    session_name: str | None = None,
) -> list[_JsonObject] | str:
    """
    Fetch child-session summaries for a parent session.

    :param server_client: Omnigent server client.
    :param conversation_id: Parent session id, e.g. ``"conv_parent123"``.
    :param limit: Maximum child rows to request, e.g. ``100``.
    :param tool: When set alongside ``session_name``, filter to
        children whose title is ``"{tool}:{session_name}"``
        server-side.
    :param session_name: See ``tool``.
    :returns: List of child summary dicts, or an error string.
    """
    params: dict[str, str | int] = {"limit": limit, "order": "desc"}
    if tool and session_name:
        params["tool"] = tool
        params["session_name"] = session_name
    resp = await server_client.get(
        f"{_session_url(conversation_id)}/child_sessions",
        params=params,
        timeout=30.0,
    )
    if resp.status_code >= 400:
        return f"Error: failed to list child sessions: {resp.status_code} {resp.text[:200]}"
    decoded: object = resp.json()
    payload = _string_object_dict(decoded)
    data = payload.get("data") if payload is not None else None
    if not isinstance(data, list):
        return "Error: server child_sessions response missing data list"
    return [item for raw in data if (item := _string_object_dict(raw)) is not None]


async def _find_existing_child_session(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent: str,
    title: str,
) -> _JsonObject | str | None:
    """
    Find an existing child session by ``(agent, title)``.

    ``sys_session_send`` promises that repeated sends to the same
    pair continue the existing child. The runner must therefore look
    up the row before trying to create a new one; otherwise the
    server's unique child-title constraint turns a continuation into
    a duplicate-create failure.

    :param server_client: Omnigent server client.
    :param conversation_id: Parent session id, e.g. ``"conv_parent123"``.
    :param agent: Sub-agent name, e.g. ``"claude"``.
    :param title: Caller-chosen child title, e.g. ``"issue-1756"``.
    :returns: Matching child summary, ``None`` when absent, or an error
        string when the server lookup failed.
    """
    children = await _list_child_sessions(
        server_client=server_client,
        conversation_id=conversation_id,
        limit=1,
        tool=agent,
        session_name=title,
    )
    if isinstance(children, str):
        return children
    for child in children:
        raw_labels = _string_object_dict(child.get("labels"))
        labels = (
            {key: value for key, value in raw_labels.items() if isinstance(value, str)}
            if raw_labels is not None
            else None
        )
        title_value = child.get("title")
        session_title = title_value if isinstance(title_value, str) else None
        if is_session_closed(
            labels, session_title, conversation_id=_optional_string(child.get("id"))
        ):
            continue
        return child
    return None


def _subagent_message_from_args(args: _JsonObject) -> str | None:
    """
    Extract the user message from ``sys_session_send`` arguments.

    The public ``SysSessionSendTool`` contract accepts ``args`` as a plain
    string. polly also sends an object with ``input`` plus metadata such as
    ``purpose`` so its guardrail can classify headless helper usage.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": "review this"}`` or
        ``{"args": {"input": "review this", "purpose": "review"}}``.
    :returns: Message text, or ``None`` when the payload is malformed.
    """
    raw_message = args.get("args")
    if isinstance(raw_message, dict):
        raw_input = raw_message.get("input")
        return raw_input if isinstance(raw_input, str) else None
    if isinstance(raw_message, str):
        return raw_message
    return None


async def _get_session_metadata(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    include_items: bool = False,
    include_usage: bool = False,
    include_liveness: bool = False,
    include_live_status: bool = False,
) -> httpx.Response:
    """
    Read a session snapshot via ``GET /v1/sessions/{id}``, light by default.

    The defaults skip every costly optional part of the snapshot: the
    transcript page, the spawn-tree usage aggregate, the runner/host
    liveness lookup, and the live-status probe of the bound runner (so
    ``status`` comes from the server's cached or persisted value). Opt in
    only to the parts the caller reads.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_abc123"``.
    :param timeout: Request timeout in seconds.
    :param headers: Optional request headers, e.g. the orchestration source.
    :param include_items: Return the latest committed ``items``.
    :param include_usage: Return ``total_cost_usd`` / ``usage_by_model``.
    :param include_liveness: Return ``runner_online`` / ``host_online``.
    :param include_live_status: Probe the bound runner for ``status`` on a
        server status-cache miss.
    :returns: The raw server response; callers map its status code.
    """
    flags = {
        "include_items": include_items,
        "include_usage": include_usage,
        "include_liveness": include_liveness,
        "include_live_status": include_live_status,
    }
    return await server_client.get(
        _session_url(session_id),
        params={name: "true" if enabled else "false" for name, enabled in flags.items()},
        headers=headers,
        timeout=timeout,
    )


async def _session_turn_actor(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> str | None:
    """Return the parent turn actor label for runner-originated callbacks."""
    _read, actor = await _read_session_turn_actor(
        server_client=server_client, conversation_id=conversation_id
    )
    return actor


async def _get_session_turn_actor_label(
    server_client: httpx.AsyncClient, session_id: str
) -> httpx.Response:
    """Read only the turn-actor label; a server without the labels route gives the snapshot."""
    resp = await server_client.get(
        f"{_session_url(session_id)}/labels",
        params={"key": _TURN_ACTOR_LABEL},
        timeout=10.0,
    )
    if resp.status_code in (404, 405):
        return await _get_session_metadata(server_client, session_id, timeout=10.0)
    return resp


async def _read_session_turn_actor(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    label_only: bool = False,
) -> tuple[bool, str | None]:
    """
    Read the session's turn-actor label.

    :param label_only: Read just that label rather than the session snapshot.
    :returns: ``(False, None)`` when the server could not be read (no response, a 5xx, 408
        or 429), so the answer is unknown; otherwise ``(True, actor)``, where ``actor`` is
        ``None`` when the session has no turn-actor label, the server answered without its
        metadata, or the local client failed (a closed client), as before deferred wakes
        named their actor.
    """
    try:
        resp = (
            await _get_session_turn_actor_label(server_client, conversation_id)
            if label_only
            else await _get_session_metadata(server_client, conversation_id, timeout=10.0)
        )
    except httpx.HTTPError:
        return False, None
    except (ValueError, RuntimeError):
        return True, None
    if resp.status_code >= 500 or resp.status_code in (408, 429):
        return False, None
    if resp.status_code != 200:
        return True, None
    decoded: object = resp.json()
    payload = _string_object_dict(decoded)
    labels = _string_object_dict(payload.get("labels")) if payload is not None else None
    if labels is None:
        return True, None
    actor = labels.get(_TURN_ACTOR_LABEL)
    return True, actor if isinstance(actor, str) and actor else None


class DeferredWakeActorUnavailable(RuntimeError):
    """The session metadata naming a deferred wake's actor could not be read."""


# a wake that names no actor runs as the session
# owner, so a failed turn-actor read is retried and then refuses the deferred work.
_DEFERRED_WAKE_ACTOR_READ_ATTEMPTS = 3
_DEFERRED_WAKE_ACTOR_RETRY_DELAY_S = 0.5
_DEFERRED_WAKE_ACTOR_UNAVAILABLE_MESSAGE = (
    "couldn't confirm which user this turn runs as (the session's details could not be read); "
    "try again"
)


async def _deferred_wake_actor(
    *,
    caller_user_id: str | None,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    label_only: bool = False,
) -> str | None:
    """
    Return the actor a deferred wake names.

    The dispatching turn's ``caller_user_id`` is that actor and needs no round trip. Only
    dispatches without one (the ``/mcp/execute`` path) read the turn-actor label; a session
    without the label (a single-user session) has no actor to name.

    :raises DeferredWakeActorUnavailable: When the label could not be read after retries.
    """
    if caller_user_id is not None:
        return caller_user_id
    if server_client is None or conversation_id is None:
        return None
    for attempt in range(1, _DEFERRED_WAKE_ACTOR_READ_ATTEMPTS + 1):
        read, actor = await _read_session_turn_actor(
            server_client=server_client, conversation_id=conversation_id, label_only=label_only
        )
        if read:
            return actor
        if attempt < _DEFERRED_WAKE_ACTOR_READ_ATTEMPTS:
            await asyncio.sleep(_DEFERRED_WAKE_ACTOR_RETRY_DELAY_S * attempt)
    raise DeferredWakeActorUnavailable(_DEFERRED_WAKE_ACTOR_UNAVAILABLE_MESSAGE)


async def _patch_subagent_label(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    key: str,
    value: str,
    *,
    skip_usage: bool = False,
) -> str | None:
    """
    Write one runner-owned sub-agent label on a child session.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: Child session id, e.g. ``"conv_abc123"``.
    :param key: Label key, e.g. ``"omnigent.subagent.dispatch_id"``.
    :param value: Label value, e.g. ``"subagent_a1b2c3d4e5f6"``.
    :param skip_usage: Ask the server to skip the snapshot's spawn-tree usage read.
    :returns: A short failure description, or ``None`` on success.
    """
    try:
        if skip_usage:
            resp = await server_client.patch(
                f"{_session_url(child_session_id)}",
                params={"include_usage": "false"},
                json={"labels": {key: value}},
                timeout=30.0,
            )
        else:
            resp = await server_client.patch(
                f"{_session_url(child_session_id)}",
                json={"labels": {key: value}},
                timeout=30.0,
            )
    except (httpx.HTTPError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if resp.status_code >= 400:
        return f"{resp.status_code} {resp.text[:200]}"
    return None


async def _record_subagent_receipt(
    server_client: httpx.AsyncClient, child_session_id: str, work_id: str
) -> None:
    """
    Mark a dispatch id as one that will never be delivered as a new result.

    Written when the parent drains the turn's result, and when a continued
    turn was stamped but its send failed. Best effort: a lost receipt costs
    one duplicate delivery after a runner restart, whereas a lost result
    would never reach the parent.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: Child session id, e.g. ``"conv_abc123"``.
    :param work_id: Dispatch id, e.g. ``"subagent_a1b2c3d4e5f6"``.
    :returns: None.
    """
    from omnigent.runner import subagent_work as _subagent_work

    error = await _patch_subagent_label(
        server_client, child_session_id, _subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY, work_id
    )
    if error is not None:
        _logger.warning(
            "Failed to record sub-agent delivery receipt for child=%s: %s",
            child_session_id,
            error,
        )


async def _post_child_message_event(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    content: list[_JsonObject],
    created_by: str | None,
) -> httpx.Response:
    """Post a child message, retrying once without best-effort attribution."""

    def _payload(actor: str | None) -> _JsonObject:
        return {
            "type": "message",
            "data": {
                "role": "user",
                "content": content,
            },
            **({"created_by": actor} if actor is not None else {}),
        }

    resp = await server_client.post(
        f"{_session_url(session_id)}/events",
        json=_payload(created_by),
        # This message is gated at the recipient's REQUEST phase, which can
        # PARK on a human ASK (e.g. session_cost_budget) up to the policy's
        # ``ask_timeout``. A 30s read budget severed that park → fail-closed
        # /retry → duplicate cards. Wait for the real verdict (one-day read
        # budget, fast connect); a non-parking eval still returns immediately.
        timeout=_ASK_GATE_DELIVERY_TIMEOUT,
    )
    if created_by is None or resp.status_code != 403:
        return resp

    _logger.debug(
        "Child message POST attribution rejected for session=%s; retrying without actor",
        session_id,
    )
    return await server_client.post(
        f"{_session_url(session_id)}/events",
        json=_payload(None),
        timeout=_ASK_GATE_DELIVERY_TIMEOUT,
    )


async def _send_to_in_flight_child(
    child_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent: str,
    title: str,
    child_display_title: str,
    wrapper_label: str | None,
    created_by: str | None = None,
) -> str:
    """Steer a message into a sub-agent whose turn is already in flight.

    The message is **posted first**; work tracking is decided only *after* the
    post succeeds, from the child's post-settled work state, under a per-child
    lock. Live completion delivery is keyed by child id (the dispatch-id label
    is read only on restart recovery), so the classify/register step is what
    governs delivery:

    * post fails — nothing was registered or stamped, so the still-running
      turn's tracking is untouched and there is nothing to roll back (the child
      is never torn down);
    * post succeeds and the child's tracked turn is **still active** — the
      message was buffered into it, so its single existing work entry is reused
      verbatim (no re-stamp) and that one completion delivers under it;
    * post succeeds and no tracked turn is active — the old turn already ended
      and the server started a new one, or the child was in-flight but untracked
      locally (e.g. after a runner restart). Either way a fresh entry is
      registered in ``running`` (not ``launching``, so the launch-timeout reaper
      leaves it alone) so the new/pre-existing turn's completion is delivered
      rather than dropped against a drained entry.

    Why the post→classify order is loss-safe: the completion path
    ``_on_proxy_stream_end`` is synchronous — it frees the turn slot and marks
    the work entry terminal in one run, with no ``await`` between. On the single
    event loop the runner shares with its sub-agent turns, that makes those two
    inseparable, so a turn that had ended by the time we classify is already
    terminal in the registry — we register fresh for the new turn and never
    reuse a drained entry. The one residual is benign: if a *buffered* turn
    completes during the post's response round-trip, we register a fresh
    ``running`` entry that no turn will complete — a harmless phantom (the real
    result already delivered under the original entry) that is cleaned up with
    the rest of the child's work on teardown. Eliminating even that would take
    the server surfacing its own buffered-vs-accepted disposition back through
    the message response; delivery is already loss-safe without it.

    Concurrent sends to one child are serialized by the per-child lock so they
    can't install divergent entries; the lock is cleaned up with the child's
    work registry (see ``in_flight_send_lock`` /
    ``unregister_subagent_work_for_session``).

    :param child_session_id: The in-flight child session id.
    :param message: Steering message text to inject.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The parent session id.
    :param agent: Sub-agent name, echoed in the handle.
    :param title: Sub-agent instance title, echoed in the handle.
    :param child_display_title: Display title for the fan-out registration.
    :param wrapper_label: Optional child ``omnigent.wrapper`` label.
    :param created_by: Human actor that sent the nudge, if known.
    :returns: A JSON handle on success; a descriptive error string otherwise.
    """
    from omnigent.runner import subagent_work as _subagent_work

    # Post first — before any register/stamp — so a failure leaves the live
    # turn's tracking untouched (nothing to roll back, never a teardown).
    try:
        msg_resp = await _post_child_message_event(
            server_client,
            child_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
        )
    except httpx.HTTPError as exc:
        return (
            f"Error: failed to steer in-flight sub-agent {agent!r} title {title!r}: "
            f"{type(exc).__name__}: {exc}"
        )
    if msg_resp.status_code >= 400:
        return (
            f"Error: failed to steer in-flight sub-agent {agent!r} title {title!r}: "
            f"{msg_resp.status_code} {msg_resp.text[:200]}"
        )
    async with _subagent_work.in_flight_send_lock(child_session_id):
        entry = _subagent_work.get_subagent_work(child_session_id)
        if entry is not None and entry.status in ("running", "waiting"):
            # The tracked turn is still active, so the post was buffered into it.
            # Reuse the one entry so its single completion delivers under it;
            # re-stamping/replacing here is what would orphan that completion.
            work_id = entry.work_id
        else:
            # No active tracked turn: the old turn ended and a fresh one started,
            # or the in-flight turn was untracked locally (post-restart). Track
            # it freshly so the completion is delivered, directly as "running"
            # (never "launching") to stay clear of the launch-timeout reaper.
            work_id = _subagent_work.new_subagent_work_id()
            _subagent_work.register_child_session(
                child_session_id,
                parent_session_id=conversation_id,
                title=child_display_title,
                tool=agent,
                session_name=title,
            )
            fresh = _subagent_work.register_subagent_work(
                parent_session_id=conversation_id,
                child_session_id=child_session_id,
                agent=agent,
                title=title,
                wrapper_label=wrapper_label,
                created_by=created_by,
                work_id=work_id,
            )
            fresh.status = "running"
            _subagent_work.apply_child_start_evidence(fresh)
            # Best-effort dispatch-id stamp for restart recovery only; the
            # in-memory entry above already makes the completion deliverable, so
            # a stamp failure degrades recovery but never live delivery.
            stamp_error = await _patch_subagent_label(
                server_client,
                child_session_id,
                _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY,
                work_id,
            )
            if stamp_error is not None:
                _logger.warning(
                    "steered sub-agent %s: dispatch-id stamp failed (%s); live "
                    "delivery is unaffected, restart recovery for this turn is degraded",
                    child_session_id,
                    stamp_error,
                )

    return json.dumps(
        {
            "task_id": child_session_id,
            "handle_id": child_session_id,
            "conversation_id": child_session_id,
            "kind": "sub_agent",
            "agent": agent,
            "title": title,
            "status": "running",
            "message": (
                f"Steered the in-flight turn of sub-agent {agent!r} title {title!r}: the "
                "message was injected into the running turn, which picks it up as it yields. "
                "The turn's single result still arrives via sys_read_inbox — don't resend to "
                "await it."
            ),
        }
    )


def _own_child_message_target(raw_target: object, conversation_id: str | None) -> str | None:
    """Return a ``sys_session_message`` target when it is the caller's registered child."""
    from omnigent.runner import subagent_work as _subagent_work

    try:
        child_id = normalize_session_id(raw_target)
    except ValueError:
        return None
    parent = _subagent_work._child_session_parents.get(child_id)
    return child_id if parent is not None and parent.parent_id == conversation_id else None


async def _execute_session_message(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """
    Send ``sys_session_message``; a turn it starts in the caller's own child reports back.

    A message to any other session takes the peer path unchanged. For an own child, a
    report the registry would drop for a turn that began while the send is in flight is
    held, so the accepted message can deliver it as its reply. Any other answer changes
    nothing.
    """
    from omnigent.runner import subagent_work as _subagent_work
    from omnigent.runner.session_message import execute_message_tool

    child_id = _own_child_message_target(args.get("session_id"), conversation_id)
    if child_id is None or server_client is None or conversation_id is None:
        return await execute_message_tool(args, server_client, conversation_id)
    hold = _subagent_work.begin_message_send_hold(child_id)
    try:
        output = await execute_message_tool(args, server_client, conversation_id)
        try:
            result = json.loads(output)
        except ValueError:
            result = None
        # Only an acknowledged message tracks a turn: an unconfirmed one may start none, and
        # a rejected one was taken by a launch that failed.
        if isinstance(result, dict) and "delivery" not in result and not result.get("rejected"):
            await _track_message_turn(
                child_id, hold, server_client=server_client, conversation_id=conversation_id
            )
    finally:
        # A report still held here stays dropped, as on the peer path.
        _subagent_work.end_message_send_hold(child_id, hold)
    return output


async def _track_message_turn(
    child_id: str,
    hold: MessageSendHold,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> None:
    """
    Track the turn an accepted message to an own child joined or started.

    Reports land on the hold through the reads and the lock wait; nothing awaits
    from the hold's end to the registration, so no report falls between them.
    """
    from omnigent.runner import subagent_work as _subagent_work

    created_by = await _session_turn_actor(
        server_client=server_client, conversation_id=conversation_id
    )
    entry = _subagent_work.get_subagent_work(child_id)
    wrapper_label = entry.wrapper_label if entry is not None else None
    if entry is None:
        # A drained result leaves no entry; read the wrapper a hard stop needs.
        with contextlib.suppress(httpx.HTTPError, ValueError):
            snap = await _get_session_metadata(server_client, child_id, timeout=10.0)
            payload = _string_object_dict(snap.json()) if snap.is_success else None
            wrapper_label = _session_wrapper_label(payload) if payload is not None else None
    async with _subagent_work.in_flight_send_lock(child_id):
        _subagent_work.end_message_send_hold(child_id, hold)
        current = _subagent_work.get_subagent_work(child_id)
        parent = _subagent_work._child_session_parents.get(child_id)
        if (
            parent is None
            or (hold.replay is None and hold.unkept_report)
            or (
                current is not None
                and (
                    not current.delivered
                    or (hold.replay is None and current.work_id != hold.start_work_id)
                )
            )
        ):
            # A live dispatch takes the message, a finished one keeps its undelivered
            # result, one that began during the send already reported, or a report the
            # send didn't keep may have been this message's turn, or one it joined.
            return
        fresh = _subagent_work.register_subagent_work(
            parent_session_id=conversation_id,
            child_session_id=child_id,
            agent=parent.tool,
            title=parent.session_name,
            wrapper_label=current.wrapper_label if current is not None else wrapper_label,
            created_by=created_by,
        )
        if hold.replay is not None:
            # The message's turn ended during the send: deliver its report as the reply,
            # and let that turn's later reports reach this dispatch.
            hold.replay()
            _subagent_work.note_message_turn_ended(child_id, hold.kept_turn, fresh.work_id)
        else:
            # Running, as an in-flight send registers, so the launch reaper leaves it.
            fresh.status = "running"
            _subagent_work.apply_child_start_evidence(fresh)
        stamp_error = await _patch_subagent_label(
            server_client,
            child_id,
            _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY,
            fresh.work_id,
            skip_usage=True,
        )
    if stamp_error is not None:
        _logger.warning(
            "messaged sub-agent %s: dispatch-id stamp failed (%s); restart recovery "
            "for this turn is degraded",
            child_id,
            stamp_error,
        )


def _subagent_model_from_args(args: _JsonObject) -> str | None:
    """
    Extract and validate the per-dispatch model from ``sys_session_send`` args.

    The optional ``model`` field lives inside the object form of
    ``args`` (``{"input": ..., "model": ...}``). Malformed values fail
    loud instead of being silently dropped — the value later crosses
    the harness spawn boundary as a ``--model`` argv element.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": {"input": "fix the bug", "model": "claude-sonnet-4-6"}}``.
    :returns: The validated model id, or ``None`` when absent.
    :raises ValueError: If ``model`` is present but not a string, or
        fails :func:`validate_model_override`.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_model = raw_message.get("model")
    if raw_model is None:
        return None
    if not isinstance(raw_model, str):
        raise ValueError("'model' must be a string when provided")
    return validate_model_override(raw_model)


async def _inherited_parent_model(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
    child_harness: str | None,
) -> str | None:
    """
    Resolve the parent session's model for a dispatch that names none.

    A user who selects a model for a session expects the whole session —
    including the sub-agents it fans out to — to run on it; without
    inheritance a dispatch that omits ``args.model`` silently lands on the
    worker/provider default. Inheritance is best-effort and skips quietly
    (unlike the explicit ``args.model`` path, which fails loud) because the
    caller asked for nothing:

    - a sub-agent spec that pins its own ``executor.model`` keeps it — the
      worker's author chose that model deliberately;
    - a child harness without model-override plumbing runs its default;
    - a parent model outside the child harness's family (e.g. a Claude
      selection dispatched to a codex worker) is not forced across vendors;
    - a child on a *different harness vendor* than the parent runs its own
      default unless an inference binding validates the id (see
      :func:`_child_is_foreign_harness` and
      :func:`_harness_has_inference_binding`). The parent's model belongs to the
      parent harness's provider vocabulary, so a foreign harness resolves it
      against its own provider where it may not be servable.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The parent session id.
    :param sub_agent_name: Name of the sub-agent being dispatched.
    :param agent_spec: Parent agent's spec.
    :param child_harness: The child's resolved harness, e.g. ``"claude-sdk"``.
    :returns: The parent's effective model to inherit, or ``None`` when
        inheritance does not apply.
    """
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    spec_model = getattr(getattr(sub_spec, "executor", None), "model", None)
    if isinstance(spec_model, str) and spec_model:
        return None
    if not harness_supports_model_override(child_harness):
        return None
    try:
        resp = await _get_session_metadata(server_client, conversation_id, timeout=10.0)
    except (httpx.HTTPError, ValueError, RuntimeError):
        return None
    if resp.status_code != 200:
        return None
    snap = _string_object_dict(resp.json())
    if snap is None:
        return None
    # Effective selection: an explicit per-session override wins over the
    # spec/CLI-resolved model; both may be absent.
    raw_model = snap.get("model_override") or snap.get("llm_model")
    if not isinstance(raw_model, str) or not raw_model:
        return None
    try:
        parent_model = validate_model_override(raw_model)
    except ValueError:
        return None
    if child_harness is not None and _dispatch_model_mismatch(child_harness, parent_model):
        _logger.info(
            "sys_session_send: not inheriting parent model %r for sub-agent %r "
            "(family mismatch with harness %s); child runs its default",
            parent_model,
            sub_agent_name,
            child_harness,
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    if (
        child_harness is not None
        and not _harness_has_inference_binding(child_harness)
        and _child_is_foreign_harness(child_harness, snap.get("harness"))
    ):
        _logger.info(
            "sys_session_send: not inheriting parent model %r for sub-agent %r "
            "(child harness %s differs from the parent harness %r); child runs "
            "its default",
            parent_model,
            sub_agent_name,
            child_harness,
            snap.get("harness"),
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return parent_model


def _subagent_reasoning_effort_from_args(args: _JsonObject) -> str | None:
    """
    Extract the optional ``reasoning_effort`` from
    ``sys_session_send`` args.

    :param args: Decoded tool arguments, e.g.
        ``{"args": {"input": "fix the bug", "reasoning_effort": "high"}}``.
    :returns: The requested effort, or ``None`` when absent.
    :raises ValueError: If ``reasoning_effort`` is present but is not a
        non-empty string.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_effort = raw_message.get("reasoning_effort")
    if raw_effort is None:
        return None
    if not isinstance(raw_effort, str) or not raw_effort:
        raise ValueError("'reasoning_effort' must be a non-empty string when provided")
    return raw_effort


def _subagent_file_ids_from_args(args: _JsonObject) -> list[str]:
    """
    Extract the optional ``file_ids`` from ``sys_session_send`` args.

    ``file_ids`` lives only in the object form of ``args``
    (``{"input": ..., "file_ids": [...]}``); the plain-string form
    carries no files. A present-but-malformed value fails loud rather
    than being silently dropped — the ids later drive a parent→child
    file copy whose failure must surface to the caller.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": {"input": "review", "file_ids": ["file_abc"]}}``.
    :returns: The requested file ids in order, or ``[]`` when absent.
    :raises ValueError: If ``file_ids`` is present but is not a non-empty
        list of unique non-empty strings.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return []
    raw_ids = raw_message.get("file_ids")
    if raw_ids is None:
        return []
    if not isinstance(raw_ids, list) or not all(isinstance(fid, str) and fid for fid in raw_ids):
        raise ValueError("'file_ids' must be a list of non-empty strings when provided")
    if not raw_ids:
        raise ValueError("'file_ids' must contain at least one file id when provided")
    if len(set(raw_ids)) != len(raw_ids):
        raise ValueError("'file_ids' must not contain duplicate file ids")
    return list(raw_ids)


def _subagent_workspace_from_args(args: _JsonObject) -> str | None:
    """Extract the optional create-time workspace from a sub-agent send."""
    raw_args = args.get("args")
    if not isinstance(raw_args, dict):
        return None
    workspace = raw_args.get("workspace")
    if workspace is None:
        return None
    if not isinstance(workspace, str) or not workspace:
        raise ValueError("'workspace' must be a non-empty string when provided")
    return workspace


async def _teardown_failed_child(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    *,
    created_child: bool,
) -> str | None:
    """Undo a failed named-send spawn so it leaves no phantom behind.

    Unregisters the runner-local child/work mappings and, when this send
    just created the server child session, deletes it. Deleting the child
    also reclaims any files copied into it before the failure — leaving an
    empty child behind would poison a retry with the same ``(agent, title)``
    (the next send would attach to the phantom instead of spawning clean)
    and orphan the copied file rows. A continued child keeps its session,
    so its already-stamped dispatch id gets a delivery receipt instead;
    otherwise a runner restart would replay the previous turn's result as
    this turn's. Used on both the copy/content failure and the
    message-post failure paths so they tear down identically.

    :returns: ``None`` when no server cleanup was needed or cleanup
        succeeded, otherwise a parent-visible warning string.
    """
    from omnigent.runner import subagent_work as _subagent_work

    entry = _subagent_work.get_subagent_work(child_session_id)
    _subagent_work.unregister_child_session(child_session_id)
    _subagent_work.unregister_subagent_work(child_session_id)
    if not created_child:
        if entry is not None:
            await _record_subagent_receipt(server_client, child_session_id, entry.work_id)
        return None

    last_error = ""
    for attempt in range(2):
        try:
            resp = await server_client.delete(
                f"{_session_url(child_session_id)}",
                timeout=30.0,
            )
        except (httpx.HTTPError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            if resp.status_code < 400:
                return None
            last_error = f"{resp.status_code} {resp.text[:200]}"
            if resp.status_code < 500:
                break
        if attempt == 0:
            await asyncio.sleep(0.1)

    _logger.warning(
        "Failed to delete child session after failed spawn: session=%s error=%s",
        child_session_id,
        last_error,
    )
    return (
        "Warning: failed to delete newly-created child session "
        f"{child_session_id!r}; retrying the same named send may attach "
        f"to that orphaned session. Delete error: {last_error}"
    )


@dataclass(frozen=True)
class CopyResult:
    """
    Outcome of building a subagent's first-turn content.

    Exactly one field is set: ``content`` on success, ``error`` on failure.
    Replaces the earlier ``(value, error)`` tuple union — the dispatch path
    branches on ``error is not None`` to tear down the child and surface the
    message to the parent agent.

    :param content: The first-turn content blocks, or ``None`` on failure.
    :param error: A human-readable error string, or ``None`` on success.
    """

    content: list[_JsonObject] | None = None
    error: str | None = None


async def _build_subagent_message_content(
    message: str,
    file_ids: list[str],
    *,
    child_session_id: str,
    parent_session_id: str,
    server_client: httpx.AsyncClient,
) -> CopyResult:
    """
    Build the child's first-turn content, copying parent files first.

    With no ``file_ids`` this returns the single ``input_text`` block the
    text-only path has always sent (byte-for-byte unchanged). With
    ``file_ids`` it copies those files from the parent into the child via
    the lineage-scoped copy endpoint, then appends one file block per
    original id (in order) referencing the MAPPED child-scoped id.

    The block type mirrors ``_resolve_forwarded_message_content``: an
    ``image/*`` content type yields ``input_image``; everything else
    yields ``input_file``. The content type comes straight from the copy
    response (preserved from the source row), so no per-file metadata
    fetch is needed; when the source had no recorded type, the filename is
    the fallback signal.

    :param message: The user message text.
    :param file_ids: Parent-owned source file ids to forward, in order.
    :param child_session_id: Destination (child) session id.
    :param parent_session_id: Source session id (the dispatching runner's
        own session), passed as the copy ``source_session_id``.
    :param server_client: Authenticated Omnigent server client.
    :returns: A :class:`CopyResult` — ``content`` set on success, ``error``
        set when the copy fails (surfaced to the parent agent).
    """
    content: list[_JsonObject] = [{"type": "input_text", "text": str(message)}]
    if not file_ids:
        return CopyResult(content=content)

    try:
        copy_resp = await server_client.post(
            f"{_session_url(child_session_id)}/resources/files:copy",
            json={"source_session_id": parent_session_id, "file_ids": file_ids},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return CopyResult(
            error=f"Error: failed to copy files to child: {type(exc).__name__}: {exc}"
        )
    if copy_resp.status_code >= 400:
        return CopyResult(
            error=(
                f"Error: failed to copy files to child: "
                f"{copy_resp.status_code} {copy_resp.text[:200]}"
            )
        )

    decoded: object = copy_resp.json()
    payload = _string_object_dict(decoded)
    mapping = _string_object_dict(payload.get("mapping")) if payload is not None else None
    if mapping is None:
        return CopyResult(error="Error: file copy response missing 'mapping'")

    for old_id in file_ids:
        entry = _string_object_dict(mapping.get(old_id))
        if entry is None:
            return CopyResult(error=f"Error: file copy mapping missing entry for {old_id!r}")
        new_id = entry.get("new_id")
        if not isinstance(new_id, str) or not new_id:
            return CopyResult(error=f"Error: file copy mapping missing new id for {old_id!r}")
        # The copy response preserves the source's content_type, so the
        # image-vs-file split uses the true type — no per-file metadata GET.
        # Fall back to a filename guess only when the source had none.
        raw_content_type = entry.get("content_type")
        content_type = raw_content_type if isinstance(raw_content_type, str) else ""
        if not content_type:
            filename = entry.get("filename")
            guessed, _ = (
                mimetypes.guess_type(filename) if isinstance(filename, str) else (None, None)
            )
            content_type = guessed or ""
        block_type = "input_image" if content_type.startswith("image/") else "input_file"
        content.append({"type": block_type, "file_id": new_id})

    return CopyResult(content=content)


def _find_subagent_spec(sub_agent_name: str, agent_spec: AgentSpec | None) -> AgentSpec | None:
    """
    Look up a named sub-agent's spec in the parent's ``sub_agents`` list.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"claude_code"``.
    :param agent_spec: Parent agent's spec. ``None`` when no spec is
        available.
    :returns: The sub-agent's spec (an :class:`AgentSpec` or structural
        equivalent), or ``None`` when absent.
    """
    if agent_spec is None:
        return None
    # Defensive access: resolvers hand us legacy / test spec objects that are
    # only structurally AgentSpec-shaped, and ``_has_subagent`` routes its
    # existence check through here, so a stub without ``sub_agents`` must miss
    # rather than raise.
    for sub_agent in getattr(agent_spec, "sub_agents", None) or []:
        if getattr(sub_agent, "name", None) == sub_agent_name:
            return sub_agent
    # Built-in web_fetch researcher: ``WebFetchTool.__init__`` appends
    # ``__web_researcher`` to the owner's live ``sub_agents`` in memory but
    # never serializes it, so it is absent from the runner's re-parsed spec.
    # Reconstruct it deterministically -- the same pure builder the
    # child-boot resolver (``workflow.py::_find_spec_by_name``) uses -- so
    # this lookup and the dispatch gate agree the sub-agent exists. Without
    # it, ``_has_subagent`` returns True while ``_subagent_harness`` /
    # ``_subagent_allowed_harnesses`` (both routed through here) return
    # ``None``, i.e. the gate and the spec lookup disagree about the same
    # name. Reconstruction is gated inside the helper on the tree actually
    # declaring ``web_fetch``, so a caller-supplied name cannot coerce an
    # arbitrary parent into a shell-capable researcher.
    from omnigent.tools.builtins.web_fetch import (
        RESEARCHER_NAME,
        reconstruct_researcher_spec,
    )

    if sub_agent_name == RESEARCHER_NAME:
        return reconstruct_researcher_spec(agent_spec)
    return None


def _canonical_subagent_workspace(
    workspace: str,
    *,
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
) -> str:
    """Validate a child workspace against its configured filesystem root."""
    # Capability check first: a sub-agent without a configured boundary can
    # never accept a workspace, so fail on that before probing the requested
    # path (no filesystem existence oracle for incapable sub-agents).
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    os_env = getattr(sub_spec, "os_env", None) if sub_spec is not None else None
    configured_root = getattr(os_env, "cwd", None) if os_env is not None else None
    if not isinstance(configured_root, str) or not configured_root:
        raise ValueError(f"sub-agent {sub_agent_name!r} has no configured os_env.cwd boundary")

    requested = Path(workspace)
    if not requested.is_absolute():
        raise ValueError("'workspace' must be an absolute path")

    # Only an absolute configured root pins a containment boundary. A relative
    # os_env.cwd (".", "./", a relative subdir) imposes no boundary, matching
    # the server's relative-cwd policy: the dispatch layer lacks the session's
    # persisted-workspace context, so resolving a relative root against the
    # runner process cwd would wrongly reject workspaces the runtime accepts.
    root = Path(configured_root).expanduser()
    canonical_root = None
    if root.is_absolute():
        try:
            canonical_root = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"sub-agent {sub_agent_name!r} os_env.cwd does not exist: {configured_root!r}"
            ) from exc
        if not canonical_root.is_dir():
            raise ValueError(
                f"sub-agent {sub_agent_name!r} os_env.cwd is not a directory: {configured_root!r}"
            )
        # Accept paths under the canonical root or the configured (possibly
        # symlinked) root spelling; reject others lexically before probing so
        # errors cannot reveal out-of-boundary paths (strict re-check follows).
        normalized = Path(os.path.normpath(workspace))
        if not (
            normalized.is_relative_to(canonical_root)
            or normalized.is_relative_to(Path(os.path.normpath(str(root))))
        ):
            raise ValueError(f"workspace is outside sub-agent {sub_agent_name!r} root")

    try:
        canonical = requested.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"workspace does not exist or cannot be resolved: {workspace!r}") from exc
    if not canonical.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace!r}")

    if canonical_root is not None and not canonical.is_relative_to(canonical_root):
        raise ValueError(f"workspace is outside sub-agent {sub_agent_name!r} root")
    return str(canonical)


def _subagent_harness(sub_agent_name: str, agent_spec: AgentSpec | None) -> str | None:
    """
    Resolve the declared harness for a named sub-agent.

    Mirrors the harness derivation in the runner's
    ``_resolve_harness_config`` (``executor.config["harness"]`` falling
    back to ``executor.type``) for the AP-style ``sub_agents`` spec
    shape. Returns ``None`` when the sub-spec or its executor cannot be
    resolved — callers treat that as "unknown harness" and fail loud.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"claude_code"``.
    :param agent_spec: Parent agent's spec. ``None`` when no spec is
        available.
    :returns: Harness id, e.g. ``"codex-native"``, or ``None``.
    """
    from omnigent.models.model_catalog import spec_harness

    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    return spec_harness(sub_spec) if sub_spec is not None else None


def _subagent_harness_override_from_args(args: _JsonObject) -> str | None:
    """
    Extract a per-dispatch harness override from ``sys_session_send`` args.

    The optional ``harness`` field lives in the object form of ``args``
    (``{"input": ..., "harness": "opencode-native"}``). Returned raw (not
    yet canonicalized) so the caller can validate it against the sub-agent
    allowlist and quote the original spelling in errors.

    :param args: Parsed ``sys_session_send`` arguments.
    :returns: The raw harness override, or ``None`` when absent.
    :raises ValueError: If ``harness`` is present but not a string.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_harness = raw_message.get("harness")
    if raw_harness is None:
        return None
    if not isinstance(raw_harness, str) or not raw_harness:
        raise ValueError("'harness' must be a non-empty string when provided")
    return raw_harness


def _subagent_cost_budget_from_args(
    args: _JsonObject,
) -> _JsonObject | None:
    """
    Extract and validate the per-dispatch cost budget from ``sys_session_send`` args.

    The optional ``cost_budget`` field is an object with max_cost_usd
    (hard limit) and/or ask_thresholds_usd (soft checkpoints). At least
    one must be present.

    :param args: Parsed ``sys_session_send`` arguments.
    :returns: A dict with max_cost_usd and/or ask_thresholds_usd, or
        ``None`` when absent.
    :raises ValueError: If cost_budget is malformed or values are invalid.
    """
    raw_args = args.get("args")
    if isinstance(raw_args, dict):
        budget = raw_args.get("cost_budget")
        if budget is None:
            return None

        if not isinstance(budget, dict):
            raise ValueError("cost_budget must be an object")

        result: _JsonObject = {}
        max_cost_value: float | None = None

        # Extract and validate max_cost_usd if present.
        if "max_cost_usd" in budget:
            max_cost = budget["max_cost_usd"]
            if max_cost is not None:
                if not isinstance(max_cost, str | int | float):
                    raise ValueError("cost_budget.max_cost_usd must be numeric")
                max_cost_value = float(max_cost)
                if max_cost_value <= 0:
                    raise ValueError("cost_budget.max_cost_usd must be > 0")
                result["max_cost_usd"] = max_cost_value

        # Extract and validate ask_thresholds_usd if present.
        if "ask_thresholds_usd" in budget:
            thresholds = budget["ask_thresholds_usd"]
            if thresholds is not None:
                if not isinstance(thresholds, list):
                    raise ValueError("cost_budget.ask_thresholds_usd must be an array")
                if not all(isinstance(threshold, str | int | float) for threshold in thresholds):
                    raise ValueError("cost_budget.ask_thresholds_usd values must be numeric")
                threshold_values = [float(threshold) for threshold in thresholds]
                if not all(threshold > 0 for threshold in threshold_values):
                    raise ValueError("cost_budget.ask_thresholds_usd values must be > 0")
                # Check that thresholds are less than max if both are set.
                if max_cost_value is not None:
                    if any(threshold >= max_cost_value for threshold in threshold_values):
                        raise ValueError("ask_thresholds_usd values must be < max_cost_usd")
                result["ask_thresholds_usd"] = threshold_values

        # At least one must be present.
        if not result:
            raise ValueError("cost_budget must include max_cost_usd and/or ask_thresholds_usd")
        return result

    return None


def _subagent_allowed_harnesses(
    sub_agent_name: str, agent_spec: AgentSpec | None
) -> frozenset[str]:
    """
    Resolve the canonical harness allowlist a sub-agent opts into.

    Reads ``executor.config.allowed_harnesses`` from the named sub-agent's
    spec — the explicit opt-in that gates ``args.harness``. Each entry is
    canonicalized so a user-facing alias still matches.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"opencode"``.
    :param agent_spec: Parent agent's spec.
    :returns: Canonical allowlisted harness ids (empty when none declared).
    """
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    if sub_spec is None:
        return frozenset()
    raw_allowed: object = sub_spec.executor.config.get("allowed_harnesses")
    if not isinstance(raw_allowed, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        canonicalize_harness(str(entry)) or str(entry)
        for entry in raw_allowed
        if isinstance(entry, str) and entry
    )


def _dispatch_model_mismatch(harness: str, model: str) -> str | None:
    """Treat configured model IDs as opaque; legacy sessions retain family checks."""
    from omnigent.errors import OmnigentError
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
    )

    config = load_runtime_inference_config()
    if binding_for_harness(config, harness) is not None:
        try:
            resolve_bound_model(config, harness, model)
        except OmnigentError as exc:
            return str(exc)
        return None
    return model_family_mismatch(harness, model)


def _harness_has_inference_binding(harness: str) -> bool:
    """Whether an inference binding owns *harness*'s model namespace.

    A bound harness resolves ids through ``resolve_bound_model`` at launch
    (see the opencode/claude launch paths in :mod:`omnigent.runner.app`), so a
    binding-validated bare id needs no ``provider/`` prefix or Databricks
    profile; ``_dispatch_model_mismatch`` has already vetted the id against
    the binding's allowlist by the time inheritance consults this.

    :param harness: The child's resolved harness, e.g. ``"opencode-native"``.
    :returns: ``True`` when a binding is configured for the harness.
    """
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    return binding_for_harness(load_runtime_inference_config(), harness) is not None


def _harness_vendor_key(canon: str) -> str:
    """Return a vendor key that unifies a harness's native/SDK spellings.

    Single-vendor harnesses key on their ``ModelFamily`` (claude / gpt / gemini),
    so ``claude-native``, ``claude-sdk`` and ``claude_sdk`` all collapse to
    ``"claude"`` and ``codex`` / ``codex-native`` to ``"gpt"``. Multi-model
    harnesses have no single family, so they key on the base name with
    ``-native`` dropped (``pi`` ↔ ``pi-native``, ``opencode`` ↔
    ``opencode-native``). The ``_``→``-`` fold lets the executor-type spelling
    ``claude_sdk`` resolve to the ``claude-sdk`` capability row.

    :param canon: A canonical harness id, e.g. ``"claude-sdk"``.
    :returns: The vendor key, e.g. ``"claude"``.
    """
    from omnigent.harness_capabilities import ModelFamily
    from omnigent.harness_plugins import harness_capabilities

    caps = harness_capabilities()
    cap = caps.get(canon) or caps.get(canon.replace("_", "-"))
    if cap is not None and cap.model_family is not ModelFamily.MULTI:
        return cap.model_family.value
    return native_terminal_name(canon) or canon


def _child_is_foreign_harness(child_harness: str, parent_harness: object) -> bool:
    """
    Report whether *child_harness* is a different harness vendor than the parent.

    The parent's model belongs to the parent harness's provider vocabulary, so a
    child on a different harness resolves it against its own provider where it
    may not be servable — inheritance should skip and let the child use its own
    default. Vendor identity is :func:`_harness_vendor_key`, which folds a
    vendor's native/SDK spellings together (``claude-native`` ↔ ``claude-sdk``,
    ``pi`` ↔ ``pi-native``) so same-vendor children inherit while genuinely
    different vendors (claude vs gpt vs pi vs opencode) skip. A child whose
    inference binding validated the id is exempted upstream by
    :func:`_harness_has_inference_binding`.

    :param child_harness: The child's resolved harness, alias or canonical.
    :param parent_harness: The parent session's ``harness`` field from its
        snapshot; a non-string (missing) is treated as "differs".
    :returns: ``True`` when inheritance should be skipped for this child.
    """
    child_canon = canonicalize_harness(child_harness)
    if child_canon is None:
        return False
    parent_canon = (
        canonicalize_harness(parent_harness) if isinstance(parent_harness, str) else None
    )
    if parent_canon is None:
        return True
    return _harness_vendor_key(parent_canon) != _harness_vendor_key(child_canon)


def _normalize_subagent_model(
    model: str,
    *,
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
    harness: str | None,
) -> str:
    """
    Localize a per-dispatch model id for the child's resolved provider.

    Runs after the family guard (see
    :func:`omnigent.models.model_override.normalize_model_for_provider` for
    the ordering rationale): a canonical vendor id is prefixed with
    ``databricks-`` when the child routes through the Databricks
    gateway, and the prefix is stripped for a vendor-direct child. When
    the child's provider cannot be determined, the id passes through
    unchanged — the existing fail-loud harness error stays the net.

    :param model: The validated requested model id, e.g.
        ``"claude-sonnet-4-6"``.
    :param sub_agent_name: Name of the sub-agent being dispatched.
    :param agent_spec: Parent agent's spec. ``None`` skips normalization.
    :param harness: The child's declared harness, e.g. ``"claude-native"``.
    :returns: The id to persist as ``model_override``.
    """
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config
    from omnigent.models.model_catalog import resolve_model_provider

    # ACP commands and the native agy CLI own their model namespaces (agy never
    # takes a Databricks spelling), even when provider credentials are shared.
    if canonicalize_harness(harness) in ("acp", "antigravity-native") or (
        harness is not None
        and binding_for_harness(load_runtime_inference_config(), harness) is not None
    ):
        return model
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    if sub_spec is None or harness is None:
        return model
    # resolve_model_provider is total — undeterminable providers come
    # back as kind "none", which normalize passes through.
    provider = resolve_model_provider(sub_spec, harness)
    normalized = normalize_model_for_provider(model, provider.kind)
    if normalized != model:
        _logger.info(
            "sys_session_send: localized model %r -> %r for sub-agent %r "
            "(harness %s, provider kind %s)",
            model,
            normalized,
            sub_agent_name,
            harness,
            provider.kind,
            extra={"session_id": runner_primary_session_id()},
        )
    return normalized


async def _execute_list_models_tool(*, agent_spec: AgentSpec | None) -> str:
    """
    Dispatch ``sys_list_models``: per-worker model availability.

    Runs the enumeration off the event loop — provider resolution reads
    config files and the listing fetches hit provider HTTP APIs (TTL-
    cached in :mod:`omnigent.models.model_catalog`).

    :param agent_spec: The calling session's agent spec; its
        ``sub_agents`` define the worker rows.
    :returns: JSON mapping of worker name (plus ``"self"``) to its
        ``{source, verified, models, note}`` row, or an error string.
    """
    if agent_spec is None:
        return "Error: sys_list_models requires an agent spec"
    from omnigent.models.model_catalog import catalog_for_spec

    catalog = await asyncio.to_thread(catalog_for_spec, agent_spec)
    return json.dumps(catalog)


def _subagent_launching_message(agent: str, title: object, task_id: str) -> str:
    """
    Tool-result text for a sub-agent dispatch whose turn is still running.

    Pre-announces the wake notice on the tool-result channel so the model
    recognises it as runtime-originated when it later arrives as a message.

    :param agent: Sub-agent name, e.g. ``"researcher"``.
    :param title: Child instance title supplied at dispatch.
    :param task_id: The child session id, doubling as the task handle.
    :returns: A one-line ``[System: ...]`` status string.
    """
    return (
        f"[System: sub-agent {agent} title {title!r} launching as task "
        f"{task_id}. Result will appear in your inbox; call sys_read_inbox to "
        "check or sys_cancel_task to interrupt it. When it finishes, the "
        "runtime posts a `[System: sub-agent ... finished ...]` wake notice "
        "into this session; that notice comes from the runtime, not from a "
        "person.]"
    )


async def _execute_subagent_tool(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    agent_spec: AgentSpec | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
) -> str:
    """
    Dispatch a sub-agent tool call (``sys_session_send``).

    Creates or reuses a child session on the server, registers a
    runner-local launch entry, posts the child message, and returns a
    launching handle immediately. The child work becomes ``running`` only
    after the child runtime emits a real busy status. When it completes,
    runner turn-end bookkeeping pushes a completion payload into the
    parent's ``sys_read_inbox`` queue.

    :param args: Parsed arguments from the LLM. Expected keys:
        ``agent`` (sub-agent name, e.g. ``"researcher"``),
        ``args`` (user message text, or an object with ``input`` plus
        optional ``purpose`` / ``model`` dispatch metadata),
        ``title`` (instance label).
    :param server_client: httpx client pointed at the Omnigent server.
    :param conversation_id: Parent session/conversation ID,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Parent agent's :class:`AgentSpec`. Used
        to resolve sub-agent name to ``agent_id``.
    :param publish_event: Optional callback for publishing child-session
        discovery events to the parent stream.
    :param session_inbox: Parent session's inbox queue for async
        completion delivery.
    :returns: JSON child-session handle, or an error string.
    """
    # Lazy import to avoid circular dependency at module load.
    from omnigent.runner import app as _runner_app
    from omnigent.runner import subagent_work as _subagent_work

    message = _subagent_message_from_args(args)
    if message is None or not message.strip():
        return "Error: sys_session_send requires non-empty args string or args.input string"
    if server_client is None:
        return "Error: sys_session_send requires server_client"
    if conversation_id is None:
        return "Error: sys_session_send requires conversation_id"
    if session_inbox is not None:
        _subagent_work._session_inboxes_ref.setdefault(conversation_id, session_inbox)
    elif conversation_id not in _subagent_work._session_inboxes_ref:
        return "Error: sys_session_send requires parent session inbox"

    try:
        model = _subagent_model_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'model': {exc}"

    try:
        reasoning_effort = _subagent_reasoning_effort_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'reasoning_effort': {exc}"

    try:
        file_ids = _subagent_file_ids_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'file_ids': {exc}"

    try:
        harness_override = _subagent_harness_override_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'harness': {exc}"

    try:
        cost_budget = _subagent_cost_budget_from_args(args)
    except (ValueError, TypeError) as exc:
        return f"Error: sys_session_send invalid 'cost_budget': {exc}"

    try:
        workspace = _subagent_workspace_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'workspace': {exc}"

    # By-session-id mode: post to an existing direct child instead of
    # spawning/continuing a named (agent, title) sub-agent.
    target_session_id = args.get("session_id")
    if isinstance(target_session_id, str) and target_session_id:
        # Fail loud on a double-addressed send. The two modes can point at
        # different children, so silently letting session_id win would
        # misroute the message with no signal to the caller.
        if args.get("agent") or args.get("title"):
            return (
                "Error: sys_session_send received both 'session_id' and "
                "'agent'/'title' — supply exactly one addressing mode"
            )
        if model is not None:
            return (
                "Error: sys_session_send 'model' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'model' to continue "
                f"session {target_session_id!r}."
            )
        if workspace is not None:
            return (
                "Error: sys_session_send 'workspace' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'workspace' to continue "
                f"session {target_session_id!r}."
            )
        if file_ids:
            return (
                "Error: sys_session_send 'file_ids' is supported only when "
                "addressing a sub-agent by 'agent'/'title'; it cannot be "
                f"forwarded to an existing session by id ({target_session_id!r})."
            )
        if harness_override is not None:
            return (
                "Error: sys_session_send 'harness' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'harness' to continue "
                f"session {target_session_id!r}."
            )
        if reasoning_effort is not None:
            return (
                "Error: sys_session_send 'reasoning_effort' applies only when a "
                "sub-agent session is first created; it cannot change an existing "
                f"session {target_session_id!r}."
            )
        if cost_budget is not None:
            return (
                "Error: sys_session_send 'cost_budget' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'cost_budget' to continue "
                f"session {target_session_id!r}."
            )
        dispatch_created_by = await _session_turn_actor(
            server_client=server_client,
            conversation_id=conversation_id,
        )
        return await _send_to_existing_session(
            target_session_id,
            message,
            server_client=server_client,
            conversation_id=conversation_id,
            publish_event=publish_event,
            created_by=dispatch_created_by,
        )

    # Named mode: (agent, title) spawn-or-continue.
    sub_agent_name = args.get("agent")
    llm_title_hint = args.get("title")
    if not isinstance(sub_agent_name, str) or not sub_agent_name:
        return "Error: sys_session_send requires 'agent' (or 'session_id')"
    if llm_title_hint is not None and not isinstance(llm_title_hint, str):
        llm_title_hint = None

    # When the LLM provides a title that matches an existing child's
    # session_name (e.g. the structured name from a prior handle), use
    # it for spawn-or-continue. Otherwise auto-generate a structured
    # name below.
    session_name: str | None = llm_title_hint if llm_title_hint else None

    # Verify the sub-agent exists in the parent spec.
    if not _has_subagent(sub_agent_name, agent_spec):
        return f"Error: sub-agent {sub_agent_name!r} not found in agent spec"

    dispatch_created_by = await _session_turn_actor(
        server_client=server_client,
        conversation_id=conversation_id,
    )

    # Use the PARENT's agent_id — inline sub-agents are part of
    # the same bundle, not separately registered. The runner
    # resolves the sub-agent spec from the parent's sub_agents
    # list when it starts the child turn.
    # Try runner-local cache first, then fall back to server query.
    parent_agent_id = _runner_app.get_session_agent_id(conversation_id)
    if parent_agent_id is None:
        try:
            sess_resp = await _get_session_metadata(server_client, conversation_id, timeout=10.0)
            if sess_resp.status_code == 200:
                parent_agent_id = sess_resp.json().get("agent_id")
        except (httpx.HTTPError, RuntimeError):
            pass
    if parent_agent_id is None:
        return "Error: cannot resolve parent agent_id for sub-agent dispatch"

    # If the LLM provided a title, try to find an existing child.
    existing: _JsonObject | str | None = None
    if session_name:
        existing = await _find_existing_child_session(
            server_client=server_client,
            conversation_id=conversation_id,
            agent=str(sub_agent_name),
            title=session_name,
        )
        if isinstance(existing, str):
            return existing
    assert not isinstance(existing, str)
    created_child = False
    child_wrapper_label: str | None = None
    work_id = _subagent_work.new_subagent_work_id()
    if existing is not None:
        child_session_id = existing.get("id")
        if not isinstance(child_session_id, str) or not child_session_id:
            return "Error: existing child session is missing id"
        if model is not None:
            # A native child bakes --model in at terminal launch, so a
            # mid-conversation override would be silently ignored there.
            return (
                f"Error: sys_session_send 'model' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'model' to continue "
                "it, or sys_session_close it first to spawn a fresh "
                "session on the requested model."
            )
        if workspace is not None:
            return (
                f"Error: sys_session_send 'workspace' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'workspace' to continue "
                "it, or sys_session_close it first to spawn a fresh session."
            )
        if file_ids:
            return (
                f"Error: sys_session_send 'file_ids' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'file_ids' to "
                "continue it, or sys_session_close it first to spawn a "
                "fresh session with the requested files."
            )
        if reasoning_effort is not None:
            return (
                f"Error: sys_session_send 'reasoning_effort' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} title "
                f"{session_name!r} already exists as {child_session_id}. Re-send "
                "without 'reasoning_effort' to continue it, or "
                "sys_session_close it first to spawn a fresh session."
            )
        if cost_budget is not None:
            return (
                f"Error: sys_session_send 'cost_budget' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'cost_budget' to "
                "continue it, or sys_session_close it first to spawn a "
                "fresh session with the requested budget."
            )
        child_wrapper_label = _session_wrapper_label(existing)
        existing_work = _subagent_work.get_subagent_work(child_session_id)
        if existing_work is not None and existing_work.status == "launching":
            # The child's turn hasn't started streaming yet, so there is no
            # active turn to inject into and a send now could race a parallel
            # start. Ask the caller to retry once it is running (a matter of a
            # beat) rather than post into that gap.
            return (
                f"Error: sub-agent {sub_agent_name!r} title {session_name!r} "
                "is still starting its turn; retry the send in a moment, or use "
                "a distinct task-based title for independent parallel work."
            )
        # A running/waiting child, or one the server reports busy, is steered
        # into its in-flight turn rather than refused — but on the in-flight
        # path so its single existing work entry is reused (or, if untracked
        # after a restart, adopted) instead of replaced. Re-stamping/replacing
        # the entry before the post is accepted is what would orphan the running
        # turn's completion (misattributed or lost). The fresh-continuation path
        # below (register launching, stamp, post) is only for a genuinely idle
        # child, where the post starts a new turn that emits its own running
        # edge.
        _named_in_flight = (
            existing_work is not None and existing_work.status in ("running", "waiting")
        ) or existing.get("busy") is True
        if _named_in_flight:
            return await _send_to_in_flight_child(
                child_session_id,
                message,
                server_client=server_client,
                conversation_id=conversation_id,
                agent=str(sub_agent_name),
                title=str(session_name),
                child_display_title=f"{sub_agent_name}:{session_name}",
                wrapper_label=child_wrapper_label,
                created_by=dispatch_created_by,
            )
    else:
        _auto_ordinal = False
        if not session_name:
            # No title hint — auto-generate a structured session name
            # (e.g. "researcher-1"). Recover ordinals from existing
            # children on first spawn after runner restart to avoid
            # duplicates.
            _all_children = await _list_child_sessions(
                server_client=server_client,
                conversation_id=conversation_id,
                tool=str(sub_agent_name),
            )
            if isinstance(_all_children, str):
                return (
                    f"Error: cannot allocate sub-agent name for "
                    f"{sub_agent_name!r}: failed to list existing "
                    f"children — {_all_children}"
                )
            _subagent_work.recover_subagent_ordinals(
                conversation_id,
                str(sub_agent_name),
                _all_children,
            )
            ordinal = _subagent_work.next_subagent_ordinal(
                conversation_id,
                str(sub_agent_name),
            )
            session_name = f"{sub_agent_name}-{ordinal}"
            _auto_ordinal = True
        child_harness = _subagent_harness(str(sub_agent_name), agent_spec)
        # Apply an allowlisted per-dispatch harness override. The sub-agent
        # spec must explicitly opt in via executor.config.allowed_harnesses,
        # and the requested harness must canonicalize into OMNIGENT_HARNESSES.
        # NOTE: the server create route (``_validated_harness_override`` in
        # server/routes/sessions.py) independently re-validates a session-create
        # override against the GLOBAL ``OMNIGENT_HARNESSES`` (plus the omnigent
        # executor-type rule), but it does NOT re-check the per-spec
        # ``allowed_harnesses`` allowlist. So this orchestrator-dispatch check is
        # the sole enforcement of that per-spec allowlist; a direct
        # ``POST /v1/sessions`` harness_override is bounded only by the global
        # allowlist.
        harness_override_canonical: str | None = None
        if harness_override is not None:
            from omnigent.spec._omnigent_compat import OMNIGENT_HARNESSES

            canonical = canonicalize_harness(harness_override) or harness_override
            allowed = _subagent_allowed_harnesses(str(sub_agent_name), agent_spec)
            if not allowed:
                return (
                    f"Error: sys_session_send 'harness' override is not "
                    f"permitted for sub-agent {sub_agent_name!r}: its spec "
                    "declares no executor.config.allowed_harnesses allowlist."
                )
            if canonical not in allowed:
                return (
                    f"Error: sys_session_send 'harness' {harness_override!r} is "
                    f"not allowlisted for sub-agent {sub_agent_name!r}: allowed "
                    f"harnesses are {sorted(allowed)}."
                )
            if canonical not in OMNIGENT_HARNESSES:
                return (
                    f"Error: sys_session_send 'harness' {harness_override!r} is "
                    f"not a known harness; must be one of {sorted(OMNIGENT_HARNESSES)}."
                )
            harness_override_canonical = canonical
            child_harness = canonical
        # Fail loud at dispatch when the child's harness needs a CLI binary
        # that isn't on PATH. Otherwise a missing CLI surfaces only as a lazy
        # first-turn failure (e.g. the pi harness raises ImportError, which the
        # parent sees as a generic "turn failed" inbox item that hides the
        # cause), and the orchestrator may re-dispatch into the same wall. The
        # which-probe here reads the same PATH the harness boot uses, so the
        # verdict can't disagree with the real launch.
        from omnigent.onboarding.harness_install import missing_harness_cli

        if child_harness is not None:
            missing_cli = missing_harness_cli(child_harness)
            if missing_cli is not None:
                # Non-npm CLIs (e.g. cursor-agent) carry an ``install_hint``
                # instead of a ``package``; using the hint avoids an
                # ``npm install -g None`` instruction.
                install = (
                    f"npm install -g {missing_cli.package}"
                    if missing_cli.package
                    else (missing_cli.install_hint or "see the harness's install docs")
                )
                return (
                    f"Error: sub-agent {sub_agent_name!r} can't start on this "
                    f"machine: harness {child_harness!r} needs the "
                    f"{missing_cli.binary!r} CLI on PATH and on a supported "
                    f"version, but it is missing or outdated. "
                    f"Install/upgrade it with: {install} "
                    f"(or don't dispatch to {sub_agent_name!r} here)."
                )
        # Validate the workspace only on the create path, after the existing-child
        # lookup, so continuation sends are rejected without probing the filesystem.
        canonical_workspace: str | None = None
        if workspace is not None:
            try:
                canonical_workspace = _canonical_subagent_workspace(
                    workspace,
                    sub_agent_name=sub_agent_name,
                    agent_spec=agent_spec,
                )
            except ValueError as exc:
                return f"Error: sys_session_send invalid 'workspace': {exc}"
        # Create child session on the server (no initial items —
        # those go via a separate POST so the server forwards them
        # to the runner and triggers a turn).
        create_body: _JsonObject = {
            "agent_id": parent_agent_id,
            "parent_session_id": conversation_id,
            "title": f"{sub_agent_name}:{session_name}",
            "sub_agent_name": sub_agent_name,
            "labels": {_subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: work_id},
        }
        if canonical_workspace is not None:
            create_body["workspace"] = canonical_workspace
        if harness_override_canonical is not None:
            create_body["harness_override"] = harness_override_canonical
        if model is not None:
            # Reject up front when the child harness would silently
            # ignore the persisted override — no silent drops.
            if not harness_supports_model_override(child_harness):
                return (
                    f"Error: sys_session_send 'model' is not supported for "
                    f"sub-agent {sub_agent_name!r}: harness "
                    f"{child_harness or 'unknown'!r} has no model-override "
                    "plumbing. Omit 'model' to use the harness default."
                )
            mismatch = _dispatch_model_mismatch(child_harness, model) if child_harness else None
            if mismatch is not None:
                return (
                    f"Error: sys_session_send 'model' rejected for sub-agent "
                    f"{sub_agent_name!r}: {mismatch}"
                )
            # Family guard first (on the requested id, so the error
            # quotes what the caller sent), then mechanical
            # canonical<->gateway-local normalization. The normalized
            # id is what the server persists as model_override.
            create_body["model_override"] = _normalize_subagent_model(
                model,
                sub_agent_name=str(sub_agent_name),
                agent_spec=agent_spec,
                harness=child_harness,
            )
        else:
            # No explicit per-dispatch model: inherit the parent session's
            # selection so the user's chosen model governs the whole session
            # tree. Best-effort — skipped when the sub-agent spec pins its
            # own model, the harness has no override plumbing, or the parent
            # model's family cannot run on the child harness.
            inherited = await _inherited_parent_model(
                server_client=server_client,
                conversation_id=conversation_id,
                sub_agent_name=str(sub_agent_name),
                agent_spec=agent_spec,
                child_harness=child_harness,
            )
            if inherited is not None:
                create_body["model_override"] = _normalize_subagent_model(
                    inherited,
                    sub_agent_name=str(sub_agent_name),
                    agent_spec=agent_spec,
                    harness=child_harness,
                )
        # A dispatch that names no effort inherits the sub-agent spec's
        # ``executor.reasoning_effort``, so a worker's default is declared
        # once in its config instead of depending on the orchestrator
        # remembering to pass it on every dispatch.
        effective_effort = reasoning_effort
        effort_source = "sys_session_send"
        if effective_effort is None:
            sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
            # ``getattr``: sub-specs also arrive as structural stubs that
            # carry only the fields a caller needed.
            spec_effort = getattr(getattr(sub_spec, "executor", None), "reasoning_effort", None)
            if isinstance(spec_effort, str) and spec_effort:
                effective_effort = spec_effort
                effort_source = f"sub-agent {sub_agent_name!r} spec"
        if effective_effort is not None:
            try:
                create_body["reasoning_effort"] = validate_effort_for_harness(
                    effective_effort,
                    child_harness,
                )
            except ValueError as exc:
                return f"Error: invalid 'reasoning_effort' from {effort_source}: {exc}"

        # Best-effort retry for auto-ordinal name collisions: a 409 means
        # another runner (or a restart race) already created a child with
        # this ordinal. Bump and retry. Not watertight — the server's
        # (parent, title) check is SELECT-then-INSERT with no DB unique
        # constraint, so truly concurrent creates can still race past it.
        _max_ordinal_retries = 5 if _auto_ordinal else 0
        _create_timeout_exc: httpx.ReadTimeout | None = None
        resp: httpx.Response | None = None
        try:
            for _ordinal_attempt in range(_max_ordinal_retries + 1):
                resp = await server_client.post("/v1/sessions", json=create_body, timeout=30.0)
                if (
                    resp.status_code == 409
                    and _auto_ordinal
                    and _ordinal_attempt < _max_ordinal_retries
                ):
                    ordinal = _subagent_work.next_subagent_ordinal(
                        conversation_id,
                        str(sub_agent_name),
                    )
                    session_name = f"{sub_agent_name}-{ordinal}"
                    create_body["title"] = f"{sub_agent_name}:{session_name}"
                    continue
                break
        except httpx.ReadTimeout as _exc:
            _create_timeout_exc = _exc
        if _create_timeout_exc is not None:
            # The read deadline elapsed after the server may have committed the
            # child session — child_session_id is unknown to us, but the
            # (parent, agent, title) triple is. Reconcile: look up the created
            # child by its expected title so we can reap its process cluster.
            # Guard the entire reconcile path against further transport errors
            # (the server may still be wedged) so any failure still returns
            # the descriptive string instead of propagating.
            _reap_warning: str = ""
            try:
                _leaked = await _find_existing_child_session(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    agent=str(sub_agent_name),
                    title=str(session_name),
                )
                if isinstance(_leaked, dict):
                    _leaked_id = _leaked.get("id") or _leaked.get("session_id")
                    if isinstance(_leaked_id, str) and _leaked_id:
                        _reap_warning = (
                            await _teardown_failed_child(
                                server_client,
                                _leaked_id,
                                created_child=True,
                            )
                            or ""
                        )
            except Exception:  # noqa: BLE001 — reconcile is best-effort; any transport error still returns the descriptive string
                pass
            _suffix = f" {_reap_warning}" if _reap_warning else ""
            return (
                f"Error: timed out waiting for child session create response "
                f"({sub_agent_name!r} / {session_name!r}); the server may have "
                f"committed the session — reaping any orphaned cluster.{_suffix} "
                "Retry the same send to continue in a fresh child."
            )
        if resp is None or resp.status_code >= 400:
            status = resp.status_code if resp is not None else 0
            text = resp.text[:200] if resp is not None else "(no response)"
            return f"Error: failed to create child session: {status} {text}"
        child_data = _string_object_dict(resp.json())
        if child_data is None:
            return "Error: server returned malformed child session data"
        child_session_id = child_data.get("session_id") or child_data.get("id")
        if not isinstance(child_session_id, str) or not child_session_id:
            return "Error: server did not return child session_id"
        remember_session_host(child_session_id, _optional_string(child_data.get("host_id")))
        child_wrapper_label = _session_wrapper_label(child_data)
        created_child = True

        # Attach a subagent_cost_budget policy to the child when requested.
        # Non-fatal: the child session is still usable without the budget.
        if cost_budget is not None:
            policy_body = {
                "name": "__subagent_cost_budget",
                "type": "python",
                "handler": "omnigent.policies.builtins.cost.subagent_cost_budget",
                "factory_params": cost_budget,  # Dict with max_cost_usd and/or ask_thresholds_usd
                "enabled": True,
            }
            try:
                pol_resp = await server_client.post(
                    f"{_session_url(child_session_id)}/policies",
                    json=policy_body,
                    timeout=10.0,
                )
                if pol_resp.status_code >= 400:
                    _logger.warning(
                        "failed to set subagent_cost_budget policy on child %s: %s %s",
                        child_session_id,
                        pol_resp.status_code,
                        pol_resp.text[:200],
                    )
            except httpx.HTTPError:
                _logger.warning(
                    "failed to set subagent_cost_budget policy on child %s",
                    child_session_id,
                    exc_info=True,
                )

    # Publish session.created on the parent's SSE stream so the
    # REPL debug panel and any client subscribers discover the
    # child session. SSE-only (transient); durability comes from
    # the conversation_store row written by the server above.
    if not parent_agent_id:
        return f"Error: missing parent agent_id for child session {child_session_id}"
    from omnigent.server.schemas import SessionCreatedEvent

    if created_child:
        _evt = SessionCreatedEvent(
            type="session.created",
            conversation_id=conversation_id,
            child_session_id=child_session_id,
            agent_id=parent_agent_id,
            parent_session_id=conversation_id,
        )
        # Route through the runner's per-session queue, NOT session_stream
        # directly: in the out-of-process (--server) runner, session_stream
        # has no subscribers (they live in the Omnigent server), so a direct
        # publish here is silently dropped. ``publish_event`` enqueues onto
        # the parent's queue, which the Omnigent server's relay republishes onto
        # session_stream — the same channel terminals use. Falls back
        # to a direct publish only for in-process callers without a queue.
        if publish_event is not None:
            publish_event(conversation_id, _evt.model_dump())
        else:
            from omnigent.runtime import session_stream

            session_stream.publish(conversation_id, _evt.model_dump())

    assert session_name is not None
    # Register the child→parent mapping so the runner can fan out the
    # child's status/preview deltas onto the PARENT's stream (the child's
    # own relay isn't running when only the parent is being viewed). The
    # title/tool/session_name are known here (we set the title above), so
    # even a cold status update carries a display name. Cleaned up when
    # the child session ends.
    if not created_child:
        # A new child carries this turn's id in its create body; a continued
        # child keeps its session, so the id is written first. A missing
        # stamp would let the previous turn's receipt mask this turn's result.
        stamp_error = await _patch_subagent_label(
            server_client, child_session_id, _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY, work_id
        )
        if stamp_error is not None:
            return f"Error: failed to record sub-agent dispatch: {stamp_error}"
    _subagent_work.register_child_session(
        child_session_id,
        parent_session_id=conversation_id,
        title=f"{sub_agent_name}:{session_name}",
        tool=sub_agent_name,
        session_name=session_name,
    )
    _subagent_work.register_subagent_work(
        parent_session_id=conversation_id,
        child_session_id=child_session_id,
        agent=str(sub_agent_name),
        title=session_name,
        wrapper_label=child_wrapper_label,
        created_by=dispatch_created_by,
        work_id=work_id,
    )
    _publish_child_launching_update(
        parent_session_id=conversation_id,
        child_session_id=child_session_id,
        title=f"{sub_agent_name}:{session_name}",
        tool=str(sub_agent_name),
        session_name=session_name,
        publish_event=publish_event,
    )

    # Copy any forwarded parent files into the child and build the
    # first-turn content (input_text plus a file block per copied id).
    # On copy failure we surface the error to the parent and post no
    # event — but first undo the registrations made above so a failed
    # spawn doesn't leak a phantom child.
    copy_result = await _build_subagent_message_content(
        message,
        file_ids,
        child_session_id=child_session_id,
        parent_session_id=conversation_id,
        server_client=server_client,
    )
    if copy_result.error is not None:
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
        )
        if teardown_warning is not None:
            return f"{copy_result.error}\n{teardown_warning}"
        return copy_result.error
    message_content = copy_result.content
    assert message_content is not None

    # Send the user message as a separate event so the server's
    # post_event forwards it to the runner and starts the child
    # turn.
    try:
        msg_resp = await _post_child_message_event(
            server_client,
            child_session_id,
            content=message_content,
            created_by=dispatch_created_by,
        )
    except httpx.HTTPError as exc:
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
        )
        error = f"Error: failed to send message to child: {type(exc).__name__}: {exc}"
        if teardown_warning is not None:
            return f"{error}\n{teardown_warning}"
        return error
    if msg_resp.status_code >= 400:
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
        )
        error = (
            f"Error: failed to send message to child: {msg_resp.status_code} {msg_resp.text[:200]}"
        )
        if teardown_warning is not None:
            return f"{error}\n{teardown_warning}"
        return error

    # Return the structured handle mirrored from ``spawn.py``. The debug panel
    # parses this to discover child sessions in the sidebar.
    return json.dumps(
        {
            "task_id": child_session_id,
            "handle_id": child_session_id,
            "conversation_id": child_session_id,
            "kind": "sub_agent",
            "agent": sub_agent_name,
            "title": session_name,
            "status": "launching",
            "message": _subagent_launching_message(sub_agent_name, session_name, child_session_id),
        }
    )


async def _send_to_existing_session(
    target_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    created_by: str | None = None,
) -> str:
    """
    Post a message to an existing direct-child session, return a handle.

    The by-session-id mode of ``sys_session_send``. **Child-only**: the
    target must be a direct child of the caller (its
    ``parent_session_id`` equals ``conversation_id``), so a caller can
    only drive sessions inside its own subtree — never a sibling or an
    unrelated session it merely has access to. Looks the target up to
    verify parentage (404 → ``session_not_found``; wrong parent or
    denied read → ``session_out_of_tree``), registers the child→parent
    fan-out and work mappings, posts the message, and returns a
    ``running`` handle immediately — the completion lands in the parent's
    ``sys_read_inbox`` queue, matching named-mode send.

    The child's ``(agent, title)`` identity, carried by the handle, the
    launching tool result, and the completion wake notice, comes from
    the ``"<agent>:<title>"`` title when it has one, and otherwise from
    the snapshot's ``sub_agent_name`` / ``agent_name`` with the verbatim
    title, so a ``sys_session_create`` child is named like a named one.

    :param target_session_id: The existing child session id, e.g.
        ``"conv_abc123"``.
    :param message: The user message text to post.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's own session id — the required
        parent of the target.
    :returns: JSON handle on success; a JSON/text error otherwise.
    """
    from omnigent.runner import subagent_work as _subagent_work

    try:
        snap = await _get_session_metadata(server_client, target_session_id, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return f"Error: sys_session_send failed to look up session: {exc}"
    if snap.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_session_id})
    if snap.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_session_id})
    if snap.status_code != 200:
        return f"Error: sys_session_send lookup returned {snap.status_code}"
    snap_data = snap.json()
    if snap_data.get("parent_session_id") != conversation_id:
        return json.dumps(
            {
                "error": "session_out_of_tree",
                "conversation_id": target_session_id,
                "message": (
                    "target is not a direct child of the calling session; "
                    "sys_session_send by session_id is child-only."
                ),
            }
        )
    if is_session_closed(
        snap_data.get("labels"), snap_data.get("title"), conversation_id=target_session_id
    ):
        return json.dumps(
            {
                "error": "session_closed",
                "conversation_id": target_session_id,
                "message": "target sub-agent session is closed; create a new session to continue.",
            }
        )
    display_title = title_without_closed_marker(
        _optional_string(snap_data.get("title")), conversation_id=target_session_id
    )
    parsed = _parse_session_title(display_title, target_session_id)
    # A sys_session_create child keeps its verbatim title and has no
    # sub_agent_name, so when the title does not parse as "<agent>:<title>"
    # the identity comes from the snapshot's agent fields instead.
    agent_label = (
        parsed.agent
        or _optional_string(snap_data.get("sub_agent_name"))
        or _optional_string(snap_data.get("agent_name"))
        or "agent"
    )
    instance_title = parsed.title if parsed.title is not None else (display_title or "")
    existing_work = _subagent_work.get_subagent_work(target_session_id)
    if existing_work is not None and existing_work.status == "launching":
        # No active turn to inject into yet; a send now could race a parallel
        # start. Ask the caller to retry once it is running.
        return (
            f"Error: session {target_session_id!r} is still starting its turn; "
            "retry the send in a moment"
        )
    # A running/waiting child, or one the server reports busy, is steered into
    # its in-flight turn on the in-flight path — reusing (or adopting) the one
    # work entry instead of replacing it, so the running turn's single
    # completion is never orphaned. The fresh continuation below is only for a
    # genuinely idle child, where the post starts a new turn.
    _by_id_in_flight = (
        existing_work is not None and existing_work.status in ("running", "waiting")
    ) or snap_data.get("busy") is True
    if _by_id_in_flight:
        return await _send_to_in_flight_child(
            target_session_id,
            message,
            server_client=server_client,
            conversation_id=conversation_id,
            agent=agent_label,
            title=instance_title,
            child_display_title=display_title or "",
            wrapper_label=_session_wrapper_label(snap_data),
            created_by=created_by,
        )
    work_id = _subagent_work.new_subagent_work_id()
    stamp_error = await _patch_subagent_label(
        server_client, target_session_id, _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY, work_id
    )
    if stamp_error is not None:
        return f"Error: failed to record sub-agent dispatch: {stamp_error}"
    _subagent_work.register_child_session(
        target_session_id,
        parent_session_id=conversation_id,
        title=display_title or "",
        tool=agent_label,
        session_name=instance_title,
    )
    _subagent_work.register_subagent_work(
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        agent=agent_label,
        title=instance_title,
        wrapper_label=_session_wrapper_label(snap_data),
        created_by=created_by,
        work_id=work_id,
    )
    _publish_child_launching_update(
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        title=display_title or "",
        tool=agent_label,
        session_name=instance_title,
        publish_event=publish_event,
    )

    try:
        msg_resp = await _post_child_message_event(
            server_client,
            target_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
        )
    except httpx.HTTPError as exc:
        await _teardown_failed_child(server_client, target_session_id, created_child=False)
        return f"Error: failed to send message to child: {type(exc).__name__}: {exc}"
    if msg_resp.status_code >= 400:
        await _teardown_failed_child(server_client, target_session_id, created_child=False)
        return (
            f"Error: failed to send message to child: {msg_resp.status_code} {msg_resp.text[:200]}"
        )

    return json.dumps(
        {
            "task_id": target_session_id,
            "handle_id": target_session_id,
            "conversation_id": target_session_id,
            "kind": "sub_agent",
            "agent": agent_label,
            "title": instance_title,
            "status": "launching",
            "message": _subagent_launching_message(agent_label, instance_title, target_session_id),
        }
    )


# The created session exists, and a transport error can hide whether its
# first task was accepted, so a blind retry could duplicate the work.
_UNCONFIRMED_FIRST_TASK_GUIDANCE = (
    "inspect this session before continuing. Do not create a replacement; "
    "do not automatically resend the task."
)

# sys_session_create argument -> session-create field, shared by the JSON
# (agent_id) and multipart (config_path) creates so neither drops one.
_SESSION_CREATE_FIELDS = (
    ("title", "title"),
    ("model", "model_override"),
    ("reasoning_effort", "reasoning_effort"),
    ("permission_mode", "permission_mode"),
)


def _session_create_fields(args: Mapping[str, object]) -> _JsonObject:
    """
    Map ``sys_session_create`` arguments to the per-session create fields.

    :param args: Tool arguments, e.g. ``{"model": "databricks-glm-5-2"}``.
    :returns: The non-empty string fields under their create names, e.g.
        ``{"model_override": "databricks-glm-5-2"}``.
    """
    fields: _JsonObject = {}
    for arg_name, field_name in _SESSION_CREATE_FIELDS:
        value = args.get(arg_name)
        if isinstance(value, str) and value:
            fields[field_name] = value
    return fields


def _build_session_create_body(
    agent_id: str,
    conversation_id: str,
    title: object,
    model: object = None,
    reasoning_effort: object = None,
    permission_mode: object = None,
) -> _JsonObject:
    """
    Build the JSON ``POST /v1/sessions`` body for ``sys_session_create``.

    ``parent_session_id`` defaults to ``conversation_id``; independent
    placements remove it before using the gated endpoint. A non-empty ``title``,
    ``model``, and ``reasoning_effort`` are included when provided. The first
    message is not part of the body: callers send it after the create, except
    that a managed placement carries it as ``initial_input``.

    ``model`` and ``reasoning_effort`` are passed through unvalidated:
    this path never resolves the child's harness (the agent is named by
    id and resolved server-side), so neither can be checked against the
    harness's capabilities here. The server validates both against their
    vocabularies at create.

    :param agent_id: The existing agent to launch, e.g. ``"ag_abc123"``.
    :param conversation_id: The caller's session id — the forced parent.
    :param title: Optional session label; included only when a non-empty
        string.
    :param model: Optional model override, e.g. ``"databricks-glm-5-2"``;
        written as ``model_override`` on the session.
    :param reasoning_effort: Optional reasoning level, e.g. ``"high"``;
        written as ``reasoning_effort`` on the session.
    :param permission_mode: Optional native permission mode, e.g.
        ``"approve-for-me"``; the server maps it to the harness's launch args.
    :returns: The JSON request body.
    """
    return {
        "agent_id": agent_id,
        "parent_session_id": conversation_id,
        **_session_create_fields(
            {
                "title": title,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "permission_mode": permission_mode,
            }
        ),
    }


def _project_argument_error(args: _JsonObject, placement: str) -> str | None:
    """
    Check the project a ``sys_session_create`` call names, before any request.

    :param args: Parsed tool arguments; a null ``project_name`` or ``project_id`` is absent.
    :param placement: The requested placement, e.g. ``"same_host"``.
    :returns: A JSON error, or ``None`` when the arguments are usable.
    """
    project_name = args.get("project_name")
    project_id = args.get("project_id")
    if project_name is not None and project_id is not None:
        return json.dumps({"error": "Provide only one of project_name or project_id"})
    for name, value in (("project_name", project_name), ("project_id", project_id)):
        if value is None:
            continue
        if placement == "child":
            return json.dumps({"error": f"{name} requires an independent placement"})
        if not isinstance(value, str) or not value.strip():
            return json.dumps({"error": f"{name} must be a nonempty string"})
    return None


async def _add_named_project(
    body: _JsonObject,
    args: _JsonObject,
    server_client: httpx.AsyncClient,
    server_info: _JsonObject,
    headers: dict[str, str],
) -> str | None:
    """
    Add the requested project ID or resolve its name for an independent create.

    Preserve explicit placement options; otherwise null out workspace and git
    so project defaults do not change the requested placement.

    :param body: The orchestrated create body to update.
    :param args: Arguments that passed :func:`_project_argument_error`.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param server_info: The server's ``GET /v1/info`` payload.
    :param headers: The create's headers, sent on a project create so the server checks the caller.
    :returns: A JSON error when the project name can't be used, else ``None``.
    """
    project_name = args.get("project_name")
    project_id = args.get("project_id")
    if project_name is None and project_id is None:
        return None
    # An older nested server refuses another project; refuse before a project is created.
    if (
        server_info.get("sibling_sessions") is True
        and server_info.get("sibling_other_project_standalone") is not True
    ):
        return json.dumps(
            {
                "error": "This server keeps nested agents in this session's project, so it "
                "does not accept project_name; omit it. No session was created."
            }
        )
    try:
        if project_id is None:
            project_id = await _project_id_for_name(
                server_client, str(project_name), headers=headers
            )
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps(
            {"error": f"Could not resolve project_name: {type(exc).__name__}: {exc}"}
        )
    body["project_id"] = project_id
    body.setdefault("workspace", None)
    body.setdefault("git", None)
    return None


async def _finalize_created_session(
    data: _JsonObject,
    *,
    conversation_id: str,
    agent_id: str,
    title: object,
    message: object,
    server_client: httpx.AsyncClient,
    publish_event: Callable[[str, _JsonObject], None] | None,
) -> str:
    """
    Register fan-out, emit ``session.created``, send any first message, and build the handle.

    Records the child→parent mapping so the child's status/preview
    deltas fan out onto the caller's stream, publishes a transient
    ``session.created`` event (durability comes from the server's
    conversation row), and returns the handle the orchestrator uses to
    drive / monitor the child. A first ``message`` goes through the
    by-id ``sys_session_send`` path, so the child's turn is tracked as
    sub-agent work whose completion reaches the caller's inbox and wakes it.

    :param data: The :class:`SessionResponse` JSON from the create call.
    :param conversation_id: The caller (parent) session id.
    :param agent_id: The launched agent id, e.g. ``"ag_abc123"``.
    :param title: The caller-supplied title (or non-str when absent).
    :param message: The caller-supplied first message (or non-str when absent).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param publish_event: Callback that enqueues an SSE event on the
        caller's outbound queue; ``None`` for in-process callers.
    :returns: JSON handle ``{conversation_id, kind, agent_id,
        agent_name, title, status}``, plus the send handle's ``handle_id``
        and ``launching`` status when a message was sent.
    """
    from omnigent.runner import subagent_work as _subagent_work
    from omnigent.server.schemas import SessionCreatedEvent

    child_id = data.get("id")
    if not isinstance(child_id, str) or not child_id:
        return json.dumps({"error": "server did not return child session id"})
    agent_name = data.get("agent_name")
    agent_label = agent_name if isinstance(agent_name, str) and agent_name else "agent"
    label = title if isinstance(title, str) else ""
    _subagent_work.register_child_session(
        child_id,
        parent_session_id=conversation_id,
        title=label,
        tool=agent_label,
        session_name=label,
    )
    evt = SessionCreatedEvent(
        type="session.created",
        conversation_id=conversation_id,
        child_session_id=child_id,
        agent_id=agent_id,
        parent_session_id=conversation_id,
    )
    if publish_event is not None:
        publish_event(conversation_id, evt.model_dump())
    handle: _JsonObject = {
        "conversation_id": child_id,
        "kind": "sub_agent",
        "agent_id": agent_id,
        "agent_name": data.get("agent_name"),
        "title": title if isinstance(title, str) else None,
        "status": data.get("status") or "created",
    }
    if isinstance(message, str) and message:
        try:
            sent = await _send_to_existing_session(
                child_id,
                message,
                server_client=server_client,
                conversation_id=conversation_id,
                publish_event=publish_event,
                created_by=await _session_turn_actor(
                    server_client=server_client, conversation_id=conversation_id
                ),
            )
        except Exception as exc:  # noqa: BLE001
            _subagent_work.unregister_subagent_work(child_id)
            sent = f"Error: {type(exc).__name__}: {exc}"
        try:
            send_handle = json.loads(sent)
        except ValueError:
            send_handle = None
        if not isinstance(send_handle, dict) or "error" in send_handle:
            return json.dumps(
                {
                    "error": (
                        f"child session created but message failed: {sent}; "
                        f"{_UNCONFIRMED_FIRST_TASK_GUIDANCE}"
                    ),
                    "conversation_id": child_id,
                }
            )
        handle.update(
            {
                key: send_handle[key]
                for key in ("task_id", "handle_id", "status", "message")
                if key in send_handle
            }
        )
    return json.dumps(handle)


async def _create_waiting_out_rate_limits(
    send: Callable[[], Awaitable[httpx.Response]],
) -> httpx.Response:
    """Send a session create, and again after each 429 while the waits fit the budget.

    Each wait is the server's ``Retry-After`` or a jittered backoff that doubles per 429,
    whichever is longer.

    :param send: Sends the create once.
    :returns: The first response that isn't a 429, else the last 429.
    """
    deadline = _create_retry_clock() + _CREATE_RATE_LIMIT_BUDGET_S
    backoff = 0.5
    while True:
        response = await send()
        if response.status_code != 429:
            return response
        delay = jittered_retry_delay(
            response, backoff=backoff, max_delay=deadline - _create_retry_clock()
        )
        if delay is None:
            return response
        await _create_retry_sleep(delay)
        backoff = min(backoff * 2, 5.0)


async def _execute_session_create(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    agent_spec: AgentSpec | None = None,
    runner_workspace: Path | None = None,
) -> str:
    """
    Create a child or an independent session (``sys_session_create``).

    Two modes, split on the provided argument (exactly one required):

    - ``agent_id`` — spawn from an existing agent via the JSON
      ``POST /v1/sessions`` create.
    - ``config_path`` — upload a NEW agent from local disk (an agent
      config YAML, agent directory, or pre-built ``.tar.gz`` bundle
      inside the caller's working directory) via the multipart
      ``POST /v1/sessions`` create.

    The default placement forces ``parent_session_id`` to the caller.
    Independent placements use the server's gated orchestration endpoint.
    A child inherits the caller's runner (server-side affinity), so an
    initial message starts a turn immediately; it is sent like a by-id
    ``sys_session_send``, so the child's completion reaches the caller's
    inbox and wakes it. Returns a handle
    the orchestrator can monitor (``sys_session_get_history`` /
    ``sys_session_get_info``) or drive (``sys_session_send`` by
    ``conversation_id``) — unlike named-mode send, it does NOT block on
    the child turn.

    Maps a 404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param args: Parsed arguments; exactly one of ``agent_id`` /
        ``config_path`` required, ``title`` / ``message`` / ``model`` /
        ``reasoning_effort`` optional in both modes, ``workflow_id`` with
        ``agent_id`` only.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: The caller's session id — the forced parent;
        ``None`` returns an error string.
    :param publish_event: SSE publish callback for ``session.created``.
    :param agent_spec: The calling agent's spec, used (with
        ``conversation_id`` / ``runner_workspace``) to resolve the
        os_env cwd that ``config_path`` is read from.
    :param runner_workspace: The runner's workspace dir, authoritative
        for the os_env cwd when present.
    :returns: JSON handle on success; a JSON error object otherwise.
    """
    if server_client is None:
        return json.dumps({"error": "sys_session_create requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "sys_session_create requires a session id"})
    agent_id = args.get("agent_id")
    config_path = args.get("config_path")
    has_agent_id = isinstance(agent_id, str) and bool(agent_id)
    has_config_path = isinstance(config_path, str) and bool(config_path)
    if has_agent_id == has_config_path:
        # Fail loud on both-or-neither: the two modes create different
        # agents, so silently preferring one would mislaunch.
        return json.dumps(
            {
                "error": (
                    "sys_session_create requires exactly one of 'agent_id' "
                    "(existing agent) or 'config_path' (new agent from a "
                    "local config)"
                )
            }
        )
    placement = args.get("placement", "child")
    if placement not in ("child", "same_host", "host", "managed"):
        return json.dumps({"error": "placement must be child, same_host, host or managed"})
    if placement != "child" and has_config_path:
        return json.dumps({"error": "Independent sessions require agent_id"})
    explicit_placement = {
        key: args[key] for key in ("host_id", "workspace", "git") if args.get(key) is not None
    }
    if explicit_placement and placement != "host":
        return json.dumps({"error": "host_id, workspace and git require placement='host'"})
    if placement == "host":
        if any(
            not isinstance(args.get(key), str) or not str(args[key]).strip()
            for key in ("host_id", "workspace")
        ):
            return json.dumps({"error": "placement='host' requires host_id and workspace"})
        git = args.get("git")
        if git is not None and (
            not isinstance(git, dict)
            or not isinstance(git.get("branch_name"), str)
            or not git["branch_name"].strip()
            or set(git) - {"branch_name", "base_branch"}
            or (
                "base_branch" in git
                and (not isinstance(git["base_branch"], str) or not git["base_branch"].strip())
            )
        ):
            return json.dumps({"error": "git requires branch_name and an optional base_branch"})
    project_error = _project_argument_error(args, placement)
    if project_error is not None:
        return project_error
    message = args.get("message")
    profile_fields = ("sandbox_provider", "sandbox_profile_id", "sandbox_profile_revision")
    selection = {key: args[key] for key in profile_fields if args.get(key) is not None}
    if selection and placement != "managed":
        return json.dumps({"error": "Sandbox profile selection requires placement='managed'"})
    if any(not isinstance(value, str) or not value.strip() for value in selection.values()):
        return json.dumps({"error": "Sandbox selection fields must be nonempty strings"})
    if selection.get("sandbox_profile_revision") and not selection.get("sandbox_profile_id"):
        return json.dumps({"error": "sandbox_profile_revision requires sandbox_profile_id"})
    if placement != "child" and message is not None:
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > SESSION_MESSAGE_MAX_CHARS
        ):
            return json.dumps(
                {
                    "error": "Provide an initial message of "
                    f"1–{SESSION_MESSAGE_MAX_CHARS} characters"
                }
            )
    permission_mode = args.get("permission_mode")
    if permission_mode is not None:
        if not isinstance(permission_mode, str) or not permission_mode.strip():
            return json.dumps({"error": "permission_mode must be a nonempty string"})
        if has_config_path:
            # A new agent's own config sets its permission mode.
            return json.dumps({"error": "permission_mode requires agent_id"})
    workflow_id = args.get("workflow_id")
    if workflow_id is not None:
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            return json.dumps({"error": "workflow_id must be a nonempty string"})
        if has_config_path:
            # The bundled create doesn't copy a workflow's plan into the journal.
            return json.dumps({"error": "workflow_id requires agent_id"})
    if has_config_path:
        return await _session_create_from_config_path(
            str(config_path),
            args,
            server_client=server_client,
            conversation_id=conversation_id,
            publish_event=publish_event,
            agent_spec=agent_spec,
            runner_workspace=runner_workspace,
        )
    body = _build_session_create_body(
        str(agent_id),
        conversation_id,
        args.get("title"),
        model=args.get("model"),
        reasoning_effort=args.get("reasoning_effort"),
        permission_mode=permission_mode,
    )
    if workflow_id is not None:
        body["workflow_id"] = workflow_id
    headers: dict[str, str] = {}
    if placement != "child":
        from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

        body.pop("parent_session_id")
        body.update(explicit_placement)
        # The server validates placement against this bound source.
        headers[ORCHESTRATION_SOURCE_HEADER] = conversation_id
        if placement == "managed":
            body["host_type"] = "managed"
            body.update(selection)
            if isinstance(message, str) and message:
                body["initial_input"] = {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": message}],
                    },
                }
    unconfirmed_creation = {
        "error": "Session creation could not be confirmed; "
        "inspect your sessions before creating another. Use sys_session_list's sessions "
        "results, then sys_session_get_info with a discovered session_id; "
        "do not automatically retry",
        "agent_id": agent_id,
        "title": args.get("title"),
    }
    create_requested = False
    try:
        endpoint = "/v1/sessions" if placement == "child" else "/v1/sessions/orchestrated"
        if placement == "host":
            endpoint += "/host"
        host_id = None
        info_data: _JsonObject = {}
        # Independent first tasks are delivered after creation, so check the server's
        # limit first rather than leave a session without its task.
        long_first_task = (
            placement in ("same_host", "host")
            and isinstance(message, str)
            and len(message) > LEGACY_SESSION_MESSAGE_MAX_CHARS
        )
        if (
            placement in ("managed", "host")
            or long_first_task
            or args.get("project_id") is not None
            or args.get("project_name") is not None
            or permission_mode is not None
            or workflow_id is not None
        ):
            info = await server_client.get("/v1/info", timeout=30.0)
            info.raise_for_status()
            info_data = info.json()
        if long_first_task:
            server_max_chars = info_data.get("session_message_max_chars")
            if not isinstance(server_max_chars, int) or isinstance(server_max_chars, bool):
                server_max_chars = LEGACY_SESSION_MESSAGE_MAX_CHARS
            if len(str(message)) > server_max_chars:
                return json.dumps(
                    {
                        "error": "This server accepts initial messages of up to "
                        f"{server_max_chars} characters; no session was created"
                    }
                )
        if (placement == "host" or args.get("project_id") is not None) and info_data.get(
            "scripted_sessions"
        ) is not True:
            return json.dumps(
                {
                    "error": "Scripted session options are unavailable on this server; "
                    "no session was created"
                }
            )
        if placement == "host":
            host_id = str(args["host_id"])
            unconfirmed_creation["host_id"] = host_id
        # An older server ignores the field, so the session would quietly start in
        # its agent's default mode instead.
        if (
            permission_mode is not None
            and info_data.get("session_create_permission_modes") is not True
        ):
            return json.dumps(
                {
                    "error": "This Omnigent server can't set a new session's permission_mode; "
                    "no session was created. Omit permission_mode to use the agent's default."
                }
            )
        if workflow_id is not None:
            features = info_data.get("features")
            # With workflows off the server refuses the create as not found,
            # which would read as a missing agent.
            if not isinstance(features, dict) or features.get("workflows") is not True:
                return json.dumps(
                    {"error": "Workflows are disabled on this server; no session was created."}
                )
            # An older server ignores the field, so the session would start without the plan.
            if info_data.get("session_create_workflow_id") is not True:
                return json.dumps(
                    {
                        "error": "This Omnigent server can't start a session as a workflow "
                        "run; no session was created. Omit workflow_id and ask the session "
                        "to load the workflow itself."
                    }
                )
        if placement == "managed":
            if (
                info_data.get("sibling_sessions") is True
                and info_data.get("sibling_session_destinations") == "current_host"
            ):
                return json.dumps(
                    {
                        "error": "Server policy only allows Add nested agent on the current host; "
                        "no session was created."
                    }
                )
            if selection.get("sandbox_profile_id"):
                features = info_data.get("features") if isinstance(info_data, dict) else None
                if not isinstance(features, dict) or features.get("sandbox_profiles") is not True:
                    return json.dumps(
                        {
                            "error": "This server does not advertise sandbox profile support; "
                            "no session was created."
                        }
                    )
            # Sent only when /v1/info reports the server accepts host_id; older servers reject it.
            host_id = (
                uuid.uuid4().hex
                if info_data.get("request_managed_sandbox_host_id") is True
                else None
            )
            if host_id is not None:
                body["host_id"] = host_id
                unconfirmed_creation["host_id"] = host_id
        project_error = await _add_named_project(body, args, server_client, info_data, headers)
        if project_error is not None:
            return project_error
        create_requested = True

        async def send_create() -> httpx.Response:
            assert server_client is not None
            if placement in ("managed", "host"):
                from omnigent.runner.session_requests import post_on_host

                return await post_on_host(
                    server_client,
                    endpoint,
                    host_id=host_id,
                    json=body,
                    headers=headers,
                    timeout=_SESSION_CREATE_TIMEOUT,
                )
            return await server_client.post(
                endpoint, json=body, headers=headers, timeout=_SESSION_CREATE_TIMEOUT
            )

        resp = await _create_waiting_out_rate_limits(send_create)
    except Exception as exc:  # noqa: BLE001
        if placement != "child" and create_requested:
            return json.dumps(unconfirmed_creation)
        return json.dumps({"error": f"sys_session_create failed: {exc}"})
    if resp.status_code == 429:
        return json.dumps(
            {
                "error": "Session creation was rate limited and not accepted; "
                "no session was created. Retry later.",
                "agent_id": agent_id,
            }
        )
    if placement != "child" and (resp.status_code >= 500 or resp.status_code == 408):
        return json.dumps(unconfirmed_creation)
    if placement in ("same_host", "host"):
        from omnigent.runner.session_requests import is_wrong_replica

        # Host loss can be reported before persistence or during the later launch.
        if is_wrong_replica(resp) or resp.status_code == 409:
            return json.dumps(unconfirmed_creation)
    if placement != "child" and resp.status_code in (404, 405):
        return json.dumps(
            {
                "error": "Independent session creation is unavailable on this server "
                "or the agent was not found",
            }
        )
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "agent_id": agent_id})
    if resp.status_code in (401, 403):
        denied = {"error": "access_denied", "agent_id": agent_id}
        if placement != "child":
            denied["detail"] = resp.text[:1000]
        return json.dumps(denied)
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"sys_session_create returned {resp.status_code}", "detail": resp.text[:200]}
        )
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Expected a session object")
    except ValueError:
        if placement != "child":
            return json.dumps(unconfirmed_creation)
        return json.dumps({"error": "server did not return a child session id"})
    if not isinstance(data.get("id"), str) or not data["id"]:
        if placement != "child":
            return json.dumps(unconfirmed_creation)
        return json.dumps({"error": "server did not return a child session id"})
    # A managed create is addressed to host_id; the session stays there, so cache it now.
    remember_session_host(data["id"], _optional_string(data.get("host_id")) or host_id)
    if placement != "child":
        handle: dict[str, object] = {
            "conversation_id": data["id"],
            "kind": "default",
            "family": data.get("family"),
            "status": data.get("status") or "created",
            "agent_id": data.get("agent_id") or agent_id,
            "title": data.get("title") or args.get("title"),
            "project_id": data.get("project_id"),
            "project_name": await _project_name_or_none(
                _optional_string(data.get("project_id")), server_client
            ),
        }
        if placement in ("same_host", "host") and args.get("message"):
            from omnigent.runner.session_message import execute_message_tool

            initial_message = json.loads(
                await execute_message_tool(
                    {"session_id": data["id"], "message": args["message"]},
                    server_client,
                    conversation_id,
                )
            )
            handle["initial_message"] = initial_message
            if initial_message.get("error"):
                handle["status"] = "created_initial_message_failed"
                handle["error"] = (
                    f"Session created, but its first task was refused or not confirmed "
                    f"({initial_message['error']}); {_UNCONFIRMED_FIRST_TASK_GUIDANCE}"
                )
        return json.dumps(handle)
    return await _finalize_created_session(
        data,
        conversation_id=conversation_id,
        agent_id=str(agent_id),
        title=args.get("title"),
        message=message,
        server_client=server_client,
        publish_event=publish_event,
    )


_BUNDLE_WALK_BENEATH_SUPPORTED = (
    all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.readlink))
    and os.listdir in os.supports_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
_BUNDLE_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
# O_NONBLOCK keeps a FIFO swapped in after the lstat from hanging the open.
_BUNDLE_FILE_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _bundle_local_agent_source(root: Path, source: Path) -> bytes:
    """
    Build gzipped agent-bundle bytes from a local source path.

    Handles the same source shapes as the CLI bundler: a standalone
    agent YAML file or an agent directory is tarred; any other file
    (e.g. a pre-built ``.tar.gz``) passes through as raw bytes for the
    server's bundle validation to accept or reject.

    Unlike the CLI bundler, no ``${VAR}`` env expansion is performed:
    expanding from the runner process environment would leak runner
    secrets into the uploaded bundle. Configs with unresolved env
    references fail loud in the server's spec validation instead.

    The source is agent-controlled, so no symlink is followed: nested
    links are packed as link members, which the server refuses, and a
    component swapped for a symlink after resolution fails the walk.
    Platforms without ``dir_fd`` traversal are refused outright.

    :param root: Resolved os_env cwd containing ``source``, e.g.
        ``Path("/work")``.
    :param source: Resolved local agent config YAML, agent directory,
        or bundle file under ``root``, e.g.
        ``Path("/work/.omnigent/agent-configs/helper.yaml")``.
    :returns: Gzipped tarball bytes for the multipart ``bundle`` part.
    :raises OSError: If the platform lacks ``dir_fd`` traversal, a
        component is missing or was swapped for a symlink, or the source
        contains a special file such as a FIFO.
    """
    if not _BUNDLE_WALK_BENEATH_SUPPORTED:
        raise OSError("safe directory traversal is unavailable on this platform")
    parts = source.relative_to(root).parts
    name = parts[-1] if parts else "."
    parent_fd = os.open(root, _BUNDLE_DIR_OPEN_FLAGS)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISREG(entry.st_mode) and source.suffix.lower() not in {".yaml", ".yml"}:
            with _open_bundle_file(name, parent_fd) as (handle, _):
                return handle.read()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            _add_bundle_entry(
                tf, name, parent_fd, "" if stat.S_ISDIR(entry.st_mode) else source.name
            )
        return buf.getvalue()
    finally:
        os.close(parent_fd)


def _add_bundle_entry(tf: tarfile.TarFile, name: str, dir_fd: int, arcname: str) -> None:
    """
    Add one bundle-source entry to ``tf``, recursing into directories.

    :param tf: Open tarball being written.
    :param name: Entry name relative to ``dir_fd``.
    :param dir_fd: Descriptor of the already-opened parent directory.
    :param arcname: Bundle member name, ``""`` for the root directory,
        e.g. ``"skills/review/SKILL.md"``.
    """
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISLNK(entry.st_mode):
        link = tarfile.TarInfo(arcname)
        link.type = tarfile.SYMTYPE
        link.linkname = os.readlink(name, dir_fd=dir_fd)
        tf.addfile(link)
        return
    if stat.S_ISDIR(entry.st_mode):
        child_dir_fd = os.open(name, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=dir_fd)
        try:
            for child in sorted(os.listdir(child_dir_fd)):
                child_arcname = f"{arcname}/{child}" if arcname else child
                _add_bundle_entry(tf, child, child_dir_fd, child_arcname)
        finally:
            os.close(child_dir_fd)
        return
    if not stat.S_ISREG(entry.st_mode):
        raise OSError(f"agent config contains an unsupported file type: {arcname}")
    with _open_bundle_file(name, dir_fd) as (handle, opened):
        member = tarfile.TarInfo(arcname)
        member.size = opened.st_size
        member.mtime = int(opened.st_mtime)
        member.mode = stat.S_IMODE(opened.st_mode)
        tf.addfile(member, handle)


@contextlib.contextmanager
def _open_bundle_file(name: str, dir_fd: int) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """
    Open a regular file without following a final symlink.

    :yields: The open file and its ``fstat``, so callers stream the
        verified descriptor instead of reopening the path.
    :raises OSError: If the file is a symlink or not a regular file.
    """
    fd = os.open(name, _BUNDLE_FILE_OPEN_FLAGS, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"agent config contains an unsupported file type: {name}")
        yield handle, opened


async def _bundle_model_override_unsupported(server_client: httpx.AsyncClient) -> str | None:
    """
    Refuse a config_path ``model`` the server cannot store.

    Servers that predate ``session_bundle_model_override`` in ``GET /v1/info``
    reject the field with a bare 400; name the cause instead, and never drop
    the model, which would run the child on the bundle's own.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``None`` when the server accepts the field; a JSON error otherwise.
    """
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        info.raise_for_status()
        supported = info.json().get("session_bundle_model_override") is True
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_create could not check server support: {exc}"})
    if supported:
        return None
    return json.dumps(
        {
            "error": "server_too_old",
            "detail": (
                "This server cannot set 'model' on a config_path child. Set "
                "executor.model in the config, create the child by agent_id, "
                "or upgrade the server."
            ),
        }
    )


def _config_path_effort_for_harness(bundle_bytes: bytes, effort: str) -> str:
    """
    Check a config_path ``reasoning_effort`` against the bundled child's harness.

    A known harness with no effort plumbing, or an effort outside its
    vocabulary, is refused instead of stored and dropped at every turn;
    aliases fold to the harness's canonical value. A harness the registry
    cannot classify (e.g. the runtime default) passes through, and launch
    filters it. The check lives at the tool boundary, not the multipart
    endpoint, so direct HTTP creates keep their shared-vocabulary rules.

    :param bundle_bytes: The gzipped bundle about to be uploaded.
    :param effort: The requested effort, e.g. ``"high"``.
    :returns: The effort to send, e.g. ``"xhigh"`` for ``"ultra"`` on codex.
    :raises ValueError: If the bundle's harness cannot use the effort.
    """
    from omnigent.models.model_catalog import spec_harness
    from omnigent.spec import load
    from omnigent.util.reasoning_effort import efforts_for_harness

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = load(
                bundle_bytes,
                dest=Path(tmpdir) / "agent",
                expand_env=False,
                enforce_handler_allowlist=True,
            )
    except Exception:  # noqa: BLE001 — the server reports an invalid bundle itself.
        return effort
    harness = spec_harness(spec)
    if efforts_for_harness(harness) is None:
        return effort
    return validate_effort_for_harness(effort, harness)


async def _upload_config_bundle(
    config_path: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
) -> _JsonObject | str:
    """
    Resolve, bundle, and upload a local agent config as a child session.

    Reads ``config_path`` from the caller's os_env working directory
    (containment-checked, mirroring the ``sys_agent_download`` write
    guard), bundles it, and proxies the multipart
    ``POST /v1/sessions`` create with ``parent_session_id`` forced to
    the caller.

    :param config_path: Caller-supplied path to the agent config YAML,
        agent directory, or ``.tar.gz`` bundle, relative to the os_env
        cwd, e.g. ``".omnigent/agent-configs/helper.yaml"``.
    :param args: Parsed tool arguments; optional ``title``, ``model``
        (sent as ``model_override``) and ``reasoning_effort``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's session id — the forced parent.
    :param agent_spec: The calling agent's spec, for os_env resolution.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: The parsed ``CreatedSessionResponse`` dict on success; a
        JSON error string otherwise.
    """
    os_spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert os_spec.cwd is not None
    resolved_cwd = Path(os_spec.cwd).resolve()
    source = (resolved_cwd / config_path).resolve()
    if not source.is_relative_to(resolved_cwd):
        return json.dumps(
            {"error": "sys_session_create config_path escapes the working directory"}
        )
    if not source.exists():
        return json.dumps({"error": "config_not_found", "config_path": config_path})
    try:
        bundle_bytes = await asyncio.to_thread(_bundle_local_agent_source, resolved_cwd, source)
    except Exception as exc:  # noqa: BLE001 — disk/tar errors become a typed tool error.
        return json.dumps({"error": f"sys_session_create failed to bundle config: {exc}"})

    for arg_name in ("model", "reasoning_effort"):
        if args.get(arg_name) is not None and not isinstance(args.get(arg_name), str):
            return json.dumps({"error": f"sys_session_create '{arg_name}' must be a string"})
    metadata: _JsonObject = {
        "parent_session_id": conversation_id,
        **_session_create_fields(args),
    }
    effort = metadata.get("reasoning_effort")
    if isinstance(effort, str):
        try:
            metadata["reasoning_effort"] = await asyncio.to_thread(
                _config_path_effort_for_harness, bundle_bytes, effort
            )
        except ValueError as exc:
            return json.dumps({"error": f"sys_session_create invalid 'reasoning_effort': {exc}"})
    if "model_override" in metadata:
        unsupported = await _bundle_model_override_unsupported(server_client)
        if unsupported is not None:
            return unsupported
    try:
        resp = await server_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={"bundle": (f"{source.name}.tar.gz", bundle_bytes, "application/gzip")},
            timeout=60.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_create failed: {exc}"})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "config_path": config_path})
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"sys_session_create returned {resp.status_code}", "detail": resp.text[:200]}
        )
    data: _JsonObject = resp.json()
    return data


async def _session_create_from_config_path(
    config_path: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    publish_event: Callable[[str, _JsonObject], None] | None,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
) -> str:
    """
    Bundle-mode ``sys_session_create``: upload a new agent and launch it.

    Delegates the resolve/bundle/upload pipeline to
    :func:`_upload_config_bundle`, validates the server's
    ``CreatedSessionResponse``, and hands off to
    :func:`_finalize_created_session`, which sends the optional first
    ``message`` and returns the orchestrator handle.

    :param config_path: Caller-supplied path to the agent config YAML,
        agent directory, or ``.tar.gz`` bundle, relative to the os_env
        cwd, e.g. ``".omnigent/agent-configs/helper.yaml"``.
    :param args: Parsed tool arguments; optional ``title``, ``message``,
        ``model`` and ``reasoning_effort``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's session id — the forced parent.
    :param publish_event: SSE publish callback for ``session.created``.
    :param agent_spec: The calling agent's spec, for os_env resolution.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: JSON handle on success; a JSON error object otherwise.
    """
    data = await _upload_config_bundle(
        config_path,
        args,
        server_client=server_client,
        conversation_id=conversation_id,
        agent_spec=agent_spec,
        runner_workspace=runner_workspace,
    )
    if isinstance(data, str):
        return data
    child_session_id = data.get("session_id")
    if not isinstance(child_session_id, str) or not child_session_id:
        return json.dumps({"error": "server did not return a child session id"})
    created_agent_id = data.get("agent_id")
    if not isinstance(created_agent_id, str) or not created_agent_id:
        # CreatedSessionResponse.agent_id is a required field — a
        # missing value is a server contract violation, not a
        # recoverable state.
        return json.dumps(
            {
                "error": "server did not return the created agent id",
                "conversation_id": child_session_id,
            }
        )

    return await _finalize_created_session(
        # Adapt the multipart CreatedSessionResponse shape to the
        # session-snapshot keys _finalize_created_session reads.
        {
            "id": child_session_id,
            "agent_name": data.get("agent_name"),
            "status": "created",
        },
        conversation_id=conversation_id,
        agent_id=created_agent_id,
        title=args.get("title"),
        message=args.get("message"),
        server_client=server_client,
        publish_event=publish_event,
    )


async def _execute_web_fetch_tool(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    agent_spec: AgentSpec | None,
    task_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
) -> str:
    """
    Dispatch a ``web_fetch`` tool call.

    Translates the user-facing ``query`` / ``url`` arguments into
    a ``sys_session_send`` invocation against the built-in
    ``__web_researcher`` sub-agent, then delegates to
    :func:`_execute_subagent_tool`. The session name embeds
    ``task_id`` so concurrent ``web_fetch`` calls from the same
    parent don't collide on the
    ``(parent_conversation_id, title)`` unique index that
    ``_execute_subagent_tool`` ultimately exercises via
    ``POST /v1/sessions``.

    :param args: Parsed LLM arguments — ``query`` (required) and
        optional ``url``.
    :param server_client: httpx client pointed at the Omnigent server.
    :param conversation_id: Parent session id,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Parent agent's spec — used by the inner
        ``_execute_subagent_tool`` to resolve the sub-agent.
    :param task_id: Calling task id; used to discriminate parallel
        ``web_fetch`` invocations from the same parent.
    :param session_inbox: Parent inbox queue for delayed sub-agent
        completion delivery.
    :returns: The researcher's findings, or an error string.
    """
    from omnigent.tools.builtins.web_fetch import (
        RESEARCHER_NAME,
        build_web_fetch_prompt,
    )

    query = args.get("query")
    if not query:
        return "Error: 'query' parameter is required."
    url = args.get("url")
    prompt = build_web_fetch_prompt(str(query), str(url) if url else None)

    # Embed task_id so each web_fetch from the same parent gets a
    # distinct child conversation (the server enforces a partial
    # unique index on (parent_conversation_id, title) where
    # title="<tool>:<session>").
    session_name = f"web_fetch_{task_id or 'anon'}"

    return await _execute_subagent_tool(
        {
            "agent": RESEARCHER_NAME,
            "args": prompt,
            "title": session_name,
        },
        server_client=server_client,
        conversation_id=conversation_id,
        agent_spec=agent_spec,
        publish_event=publish_event,
        session_inbox=session_inbox,
    )


def _web_search_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``web_search`` builtin's config dict from the parent spec.

    Mirrors ``ToolManager._register_builtin_tools``: scans
    ``spec.tools.builtins`` for the entry named ``"web_search"`` and returns
    its ``config`` (``search_provider`` + credentials). Empty dict when the
    builtin is declared as a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The web_search config dict, e.g.
        ``{"search_provider": "nimble", "api_key": "..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "web_search":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_web_search_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``web_search`` tool call to the spec's configured backend.

    Builds ``WebSearchTool`` from the spec's ``web_search`` builtin config and
    runs its synchronous ``invoke`` off the event loop (the backend makes a
    blocking HTTP call).

    ``llm_provider`` comes from the same helper session setup uses
    (:func:`~omnigent.llms.routing.web_search_native_passthrough_provider`),
    so dispatch preserves the session-setup invariants: on OpenAI
    Responses-compatible harnesses the native ``web_search_preview``
    passthrough is kept (``invoke()`` raises its fence if a function call
    ever reaches this path — defensive, the provider executes server-side);
    every other harness/model runs in function-tool mode.

    :param args: Parsed LLM arguments — ``query`` (required).
    :param agent_spec: Parent agent's spec; carries the web_search config + model.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The formatted search results, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.web_search import WebSearchTool

    config = _web_search_config_from_spec(agent_spec)
    # Same helper as ToolManager._create_web_search, so dispatch and
    # session-setup advertisement cannot drift.
    from omnigent.llms.routing import web_search_native_passthrough_provider

    executor = getattr(agent_spec, "executor", None)
    llm_provider = web_search_native_passthrough_provider(
        getattr(executor, "model", None), getattr(executor, "harness_kind", None)
    )
    tool = WebSearchTool(config=config, llm_provider=llm_provider)
    ctx = ToolContext(
        task_id=task_id or "web_search",
        agent_id=agent_id or "web_search",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _web_read_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``web_read`` builtin's config dict from the parent spec.

    Mirrors :func:`_web_search_config_from_spec`: scans ``spec.tools.builtins``
    for the entry named ``"web_read"`` and returns its ``config``
    (read_provider + credentials + optional driver). Empty dict when the
    builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The web_read config dict, e.g.
        ``{"read_provider": "nimble", "api_key": "..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "web_read":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_web_read_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``web_read`` tool call to the spec's configured backend.

    Builds ``WebReadTool`` from the spec's ``web_read`` builtin config and
    runs its synchronous ``invoke`` off the event loop (the backend makes a
    blocking HTTP call), mirroring :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``url`` (required).
    :param agent_spec: Parent agent's spec; carries the web_read config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The extracted page content, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.web_read import WebReadTool

    config = _web_read_config_from_spec(agent_spec)
    tool = WebReadTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "web_read",
        agent_id=agent_id or "web_read",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _nimble_research_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``nimble_research`` builtin's config dict from the parent spec.

    Mirrors :func:`_web_search_config_from_spec`: scans ``spec.tools.builtins``
    for the entry named ``"nimble_research"`` and returns its ``config``
    (credentials + agent instance id + polling knobs). Empty dict when the
    builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The nimble_research config dict, e.g.
        ``{"api_key": "...", "agent_id": "wsa_..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "nimble_research":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_nimble_research_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``nimble_research`` tool call to Nimble's Agent API v2.

    Builds ``NimbleResearchTool`` from the spec's ``nimble_research`` builtin config
    and runs its synchronous ``invoke`` off the event loop (the backend blocks
    on the start → poll → result lifecycle), mirroring
    :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``task`` (required), ``effort`` (optional).
    :param agent_spec: Parent agent's spec; carries the nimble_research config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The JSON envelope, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.nimble_research import NimbleResearchTool

    config = _nimble_research_config_from_spec(agent_spec)
    tool = NimbleResearchTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "nimble_research",
        agent_id=agent_id or "nimble_research",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _nimble_extract_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``nimble_extract`` builtin's config dict from the parent spec.

    Mirrors :func:`_nimble_research_config_from_spec`: scans
    ``spec.tools.builtins`` for the entry named ``"nimble_extract"`` and
    returns its ``config`` (credentials + optional template/timeout). Empty
    dict when the builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The nimble_extract config dict, e.g.
        ``{"api_key": "...", "template": "google_search"}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "nimble_extract":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_nimble_extract_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``nimble_extract`` tool call to Nimble's Extract Templates run
    endpoint.

    Builds ``NimbleExtractTool`` from the spec's ``nimble_extract`` builtin
    config and runs its synchronous ``invoke`` off the event loop (the backend
    makes a blocking HTTP call), mirroring :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``params`` (required object).
    :param agent_spec: Parent agent's spec; carries the nimble_extract config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The structured JSON, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.nimble_extract import NimbleExtractTool

    config = _nimble_extract_config_from_spec(agent_spec)
    tool = NimbleExtractTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "nimble_extract",
        agent_id=agent_id or "nimble_extract",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _hindsight_config_from_spec(agent_spec: AgentSpec | None, tool_name: str) -> dict[str, str]:
    """
    Return a Hindsight builtin's config dict from the parent spec.

    Mirrors ``ToolManager._register_builtin_tools``: scans ``spec.tools.builtins``
    for the entry named *tool_name* (e.g. ``"hindsight_recall"``) and returns its
    ``config`` (api_key, bank_id, etc.). Empty dict when declared bare or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :param tool_name: The Hindsight tool name to look up.
    :returns: The builtin's config dict.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == tool_name:
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_hindsight_tool(
    args: _JsonObject,
    *,
    tool_name: str,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a Hindsight memory tool call (retain / recall / reflect).

    Builds the tool from the spec's builtin config and runs its synchronous
    ``invoke`` off the event loop (it makes a blocking HTTP call to Hindsight).
    The bank is resolved inside the tool from ``config.bank_id`` → ``ctx.agent_id``
    → ``ctx.conversation_id``, so the real ``agent_id`` is threaded through here.

    :param args: Parsed LLM arguments (``content`` for retain, ``query`` otherwise).
    :param tool_name: The Hindsight tool name being dispatched.
    :param agent_spec: Parent agent's spec; carries the Hindsight builtin config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id — the default memory bank.
    :returns: The tool's string result, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins import get_builtin_tool

    config = _hindsight_config_from_spec(agent_spec, tool_name)
    tool = get_builtin_tool(tool_name, config)
    if tool is None:
        return f"Hindsight tool {tool_name!r} is not available."
    ctx = ToolContext(
        task_id=task_id or tool_name,
        agent_id=agent_id or tool_name,
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _has_subagent(
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
) -> bool:
    """
    Check whether a sub-agent name exists in the parent spec.

    Searches both ``sub_agents`` (AP-style spec) and ``tools``
    dict (omnigent inner loader) for a matching name.

    :param sub_agent_name: Name of the sub-agent, e.g.
        ``"researcher"``.
    :param agent_spec: Parent agent's spec. ``None`` when no
        spec is available.
    :returns: ``True`` if the sub-agent is declared.
    """
    if agent_spec is None:
        return False
    # AP-style spec: sub_agents list, including the synthesized
    # ``__web_researcher``. Routed through the single resolver so the gate
    # and every downstream harness / allowlist lookup agree about whether a
    # name exists (see :func:`_find_subagent_spec`).
    if _find_subagent_spec(sub_agent_name, agent_spec) is not None:
        return True
    # Omnigent inner loader: tools dict with AgentTool entries
    tools = getattr(agent_spec, "tools", None)
    if isinstance(tools, dict) and sub_agent_name in tools:
        return True
    return False


# ── Timer dispatch ─────────────────────────────────────────────
# Long top-level timers are saved by the server, so they survive runner restarts; others
# stay in this runner's memory. Both check arguments with ``validate_timer_set_args``.


def _runner_timer_warning(reason: str) -> str:
    """The agent-facing caveat for a timer kept in this runner's memory, for *reason*."""
    return (
        f"This timer is kept only in this runner's memory: {reason}. It is lost if the "
        "runner stops or restarts before it fires (a crash or update, the host sleeping or "
        "rebooting, or the session moving to another runner), and a firing is skipped if "
        "the server can't be reached at that moment. Until it fires, it keeps the runner "
        "from shutting down when idle."
    )


async def _server_saves_timers(server_client: httpx.AsyncClient) -> bool:
    """Whether the server advertises durable timers; an unreachable one saves none."""
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        info.raise_for_status()
        return info.json().get("session_timers") is True
    except (httpx.HTTPError, ValueError):
        return False


async def _execute_timer_set(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    caller_user_id: str | None = None,
) -> str:
    """
    Set a timer that wakes this session: on the server when it can save it, else here.

    :param args: Parsed arguments. Keys: ``seconds`` (number),
        ``repeat`` (bool, default False), ``note`` (optional str).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Session the timer wakes, e.g. ``"conv_abc123"``.
    :returns: JSON with ``timer_id``, ``status`` and ``durable``, plus a ``warning`` for a
        timer kept in this runner, or ``{"error"}``.
    """
    validated = validate_timer_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    seconds, repeat, note = validated
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "timer requires server_client and conversation_id"})
    # The setting turn's actor is resolved before choosing where the timer lives. The server
    # saves only the session owner's timers, so one set by a collaborator stays in this runner.
    try:
        created_by = (
            await _deferred_wake_actor(
                caller_user_id=caller_user_id,
                server_client=server_client,
                conversation_id=conversation_id,
                # Every timer pays this read, so it fetches only the label.
                label_only=True,
            )
            if deferred_wake_actor_enabled()
            else None
        )
    except DeferredWakeActorUnavailable as exc:
        _logger.warning(
            "sys_timer_set refused in session=%s: %s",
            conversation_id,
            exc,
            extra={"session_id": conversation_id},
        )
        return json.dumps({"error": f"The timer was not set: {exc}."})
    durable_min_seconds = resolve_durable_timer_min_seconds()
    if seconds < durable_min_seconds:
        # Whole-minute minima keep the production wording. A shortened test
        # minimum such as 30 s would otherwise say "under 0 minutes".
        if durable_min_seconds % 60 == 0:
            minutes = int(durable_min_seconds) // 60
            reason = f"timers under {minutes} minutes aren't saved on the server"
        else:
            reason = f"timers under {durable_min_seconds:g} seconds aren't saved on the server"
    elif not await _server_saves_timers(server_client):
        reason = "this server doesn't save timers, or couldn't be reached to save it"
    else:
        saved = await _save_server_timer(
            server_client, conversation_id, seconds, repeat, note, created_by=created_by
        )
        if "error" in saved or saved.get("durable") is True:
            return json.dumps(saved)
        reason = str(saved.get("reason") or "the server didn't save it")
    # Every firing of a runner-kept timer is the setting turn's actor's, not the owner's.
    return _set_runner_timer(
        conversation_id, server_client, seconds, repeat, note, reason, created_by=created_by
    )


async def _save_server_timer(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    seconds: float,
    repeat: bool,
    note: str | None,
    *,
    created_by: str | None = None,
) -> _JsonObject:
    """
    Ask the server to save the timer.

    :param created_by: Actor whose turn set the timer, if known; the server saves only
        the session owner's timers.
    :returns: The server's reply: ``durable`` true with the saved timer, or ``durable``
        false with the ``reason`` it keeps none for this session; else ``{"error"}``.
    """
    body: _JsonObject = {"seconds": seconds, "repeat": repeat, "note": note}
    if created_by is not None:
        body["created_by"] = created_by
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/timers",
            json=body,
            timeout=30.0,
        )
        if resp.status_code < 400:
            return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        # The server may have saved the timer before its reply was lost.
        return {"error": f"sys_timer_set failed ({exc}); the timer may still have been set"}
    # A server without the created_by field refuses it before saving anything; it can't say
    # whose timer it is, so this runner keeps it.
    if created_by is not None and resp.status_code == 400 and "unknown timer fields" in resp.text:
        return {"durable": False, "reason": "this server can't record who set the timer"}
    error = f"server returned {resp.status_code}"
    if resp.status_code >= 500:
        # A gateway can answer 502 or 504 after the server saved the timer.
        error += "; the timer may still have been set"
    return {"error": error, "details": resp.text[:1000]}


def _set_runner_timer(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    seconds: float,
    repeat: bool,
    note: str | None,
    reason: str,
    *,
    created_by: str | None = None,
) -> str:
    """
    Start a timer in this runner's memory, which posts its wake to the session.

    :param reason: Why the server isn't keeping it, e.g. ``"this server doesn't save
        timers"``; the result's ``warning`` names it.
    :param created_by: Actor whose turn set the timer; every firing is posted as theirs.
    :returns: JSON with ``timer_id``, ``status``, ``durable`` false and the ``warning``.
    """
    from omnigent.runner import app as _app

    timer_id = f"timer_{uuid.uuid4().hex}"
    task = asyncio.create_task(
        _timer_loop(
            timer_id=timer_id,
            conversation_id=conversation_id,
            seconds=seconds,
            repeat=repeat,
            note=note,
            server_client=server_client,
            created_by=created_by,
        ),
        name=f"timer-{timer_id}",
    )
    _app.register_timer(conversation_id, timer_id, task)
    return json.dumps(
        {
            "timer_id": timer_id,
            "status": "scheduled",
            "durable": False,
            "warning": _runner_timer_warning(reason),
            "seconds": seconds,
            "repeat": repeat,
            "note": note,
        }
    )


# Nobody waits on a timer wake, so it can wait out a rate limit for longer than an
# interactive request would.
_TIMER_WAKE_RATE_LIMIT_BUDGET_S = 120.0


async def _timer_loop(
    *,
    timer_id: str,
    conversation_id: str,
    seconds: float,
    repeat: bool,
    note: str | None,
    server_client: httpx.AsyncClient,
    created_by: str | None = None,
) -> None:
    """
    Background loop: sleep then fire timer notifications.

    :param timer_id: Unique timer id, e.g. ``"timer_a1b2..."``.
    :param conversation_id: Session to fire into.
    :param seconds: Delay between firings.
    :param repeat: Loop indefinitely when True.
    :param note: Optional note echoed in firing text.
    :param server_client: httpx client for persistence.
    :param created_by: Actor whose turn set the timer. The server attributes each
        firing to them only while they can still edit the session.
    """
    from omnigent.runner import app as _app
    from omnigent.runner.subagent_work import DEFERRED_WAKE_ORIGIN, wake_response_not_run

    try:
        while True:
            await asyncio.sleep(seconds)
            text = f"[System: timer {timer_id} fired]"
            if note:
                text += f"\nnote: {note!r}"
            plain_data: _JsonObject = {
                "role": "user",
                "is_meta": True,
                "content": [{"type": "input_text", "text": text}],
            }
            plain_wake: _JsonObject = {"type": "message", "data": plain_data}
            wake = plain_wake
            if created_by is not None:
                # Attributed to the actor who set the timer; the server records the wake as
                # a notice instead of running it once that actor can no longer edit.
                wake = {
                    **plain_wake,
                    "created_by": created_by,
                    "data": {**plain_data, "origin": DEFERRED_WAKE_ORIGIN},
                }
            try:
                # A rate limiter refuses before the server takes the wake, so it is
                # safe to wait the limit out and send it again.
                resp = await wait_out_rate_limits(
                    lambda wake=wake: server_client.post(
                        f"{_session_url(conversation_id)}/events", json=wake, timeout=30.0
                    ),
                    budget_s=_TIMER_WAKE_RATE_LIMIT_BUDGET_S,
                )
                if resp.status_code == 429:
                    _logger.error(
                        "Timer %s fired, but %s stayed rate limited past the retry budget; "
                        "the wake was not delivered",
                        timer_id,
                        conversation_id,
                        extra={
                            "session_id": conversation_id,
                            "timer_id": timer_id,
                            "fallback_reason": "rate_limited",
                        },
                    )
                else:
                    if created_by is not None and resp.status_code == 403:
                        # Only a server that does not accept runner attribution answers 403
                        # here; deliver the firing unattributed, as before.
                        _logger.debug(
                            "Timer %s firing attribution rejected for %s; retrying without actor",
                            timer_id,
                            conversation_id,
                            extra={"session_id": conversation_id},
                        )
                        resp = await server_client.post(
                            f"{_session_url(conversation_id)}/events",
                            json=plain_wake,
                            timeout=30.0,
                        )
                    # httpx does not raise on 4xx/5xx by default; treat those
                    # as delivery failures so they share the warning path below.
                    resp.raise_for_status()
                    if created_by is not None and wake_response_not_run(resp):
                        # Every later firing would be recorded as the same notice.
                        _logger.info(
                            "Timer %s stopped: the user who set it can no longer edit %s",
                            timer_id,
                            conversation_id,
                            extra={"session_id": conversation_id},
                        )
                        break
            except (TimeoutError, httpx.HTTPError, ValueError):
                _logger.warning(
                    "Timer %s firing persist failed for %s",
                    timer_id,
                    conversation_id,
                    exc_info=True,
                    extra={"session_id": conversation_id},
                )
            if not repeat:
                break
    except asyncio.CancelledError:
        return
    finally:
        _app.unregister_timer(conversation_id, timer_id)


async def _execute_timer_cancel(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
) -> str:
    """
    Cancel one of this session's timers by ``timer_id``: this runner's own, or the server's.

    :param args: Parsed arguments with ``timer_id`` (string).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Session the timer belongs to.
    :returns: JSON with ``status`` ``"cancelled"`` or ``"not_found"``, or ``{"error"}``.
    """
    from omnigent.runner import app as _app

    timer_id = args.get("timer_id")
    if not isinstance(timer_id, str) or not timer_id:
        return json.dumps({"error": "timer_id is required"})
    if conversation_id is None:
        return json.dumps({"error": "timer_cancel requires conversation_id"})
    if _app.cancel_timer(conversation_id, timer_id):
        return json.dumps({"timer_id": timer_id, "status": "cancelled"})
    if server_client is None or canonical_scheduled_task_id(timer_id) is None:
        return json.dumps({"timer_id": timer_id, "status": "not_found"})
    try:
        resp = await server_client.delete(
            f"{_session_url(conversation_id)}/timers/{timer_id}", timeout=30.0
        )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"sys_timer_cancel failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"timer_id": timer_id, "status": "not_found"})
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    return json.dumps(resp.json())


async def _execute_comment_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``list_comments`` and ``update_comment``.

    The runner is a separate subprocess from the Omnigent server and has no
    in-process ``CommentStore``. This handler uses ``server_client`` to
    call the Omnigent server's REST API (``GET/PATCH
    /v1/sessions/{id}/comments``), following the same pattern as the
    file tools.

    :param tool_name: ``"list_comments"`` or ``"update_comment"``.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param conversation_id: Current session id, e.g.
        ``"conv_abc123"``. Required for per-session comment scoping.
    :param server_client: HTTP client pointed at the Omnigent server.
        ``None`` if unavailable (returns an error string).
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})

    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    base = f"{_session_url(conversation_id)}/comments"

    if tool_name == ListCommentsTool.name():
        params: dict[str, str] = {}
        path = args.get("path")
        if isinstance(path, str) and path:
            params["path"] = path
        try:
            resp = await server_client.get(base, params=params, timeout=30.0)
            if resp.status_code != 200:
                return json.dumps({"error": f"list_comments returned {resp.status_code}"})
            all_comments: list[_JsonObject] = resp.json()
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": f"list_comments failed: {exc}"})
        # The server's GET endpoint only supports ?path= filtering;
        # apply status filter client-side.
        status_filter = _optional_string(args.get("status"))
        if status_filter is not None:
            all_comments = [c for c in all_comments if c.get("status") == status_filter]
        return json.dumps({"comments": all_comments})

    # update_comment
    comment_id = _optional_string(args.get("comment_id"))
    status = _optional_string(args.get("status"))
    if not comment_id:
        return json.dumps({"error": "missing required argument: comment_id"})
    if not status:
        return json.dumps({"error": "missing required argument: status"})
    _valid_statuses = {"draft", "addressed"}
    if status not in _valid_statuses:
        return json.dumps(
            {"error": f"invalid status {status!r}; must be one of {sorted(_valid_statuses)}"}
        )
    try:
        resp = await server_client.patch(
            f"{base}/{_route_identifier(comment_id, 'Comment')}",
            json={"status": status},
            timeout=30.0,
        )
        if resp.status_code == 404:
            return json.dumps({"error": f"comment not found: {comment_id}"})
        if resp.status_code != 200:
            return json.dumps({"error": f"update_comment returned {resp.status_code}"})
        return json.dumps({"comment": resp.json()})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"update_comment failed: {exc}"})


async def _execute_browser_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    agent_spec: object = None,
    harness: str | None = None,
) -> str:
    """
    Runner-local handler for the ``browser_*`` embedded-browser tools.

    When ``host_chrome_browser_enabled`` says the session's host Chrome drives the
    agent's browser tools, the action runs there
    (``omnigent/runner/chrome_browser_agent.py``).

    Otherwise it does the blocking round-trip that drives the Omnigent desktop
    app's embedded browser: POST ``/v1/sessions/{conversation_id}/browser/
    action_request`` with ``{action, args}`` (where ``action`` is the
    tool name minus the ``browser_`` prefix) and return the server's JSON
    response as the tool output, preserving screenshots as native images.
    The server parks a Future,
    publishes ``browser.action_request`` on the session stream, and
    resolves the Future when the winning renderer POSTs the action
    result — so this POST stays open until the action completes or the
    server's 30s browser-action await elapses.

    Mirrors the ask-gate ``server_client.post`` pattern in
    ``_execute_subagent_tool`` (with a much shorter read budget — see
    ``_BROWSER_ACTION_TIMEOUT``). On the runner-side read timeout
    (should not fire before the server returns its own clean timeout JSON,
    since read(60) > server await(30)), returns the same timeout-error JSON
    so the LLM always sees a clean tool error rather than an exception.

    :param tool_name: The browser tool name, e.g. ``"browser_navigate"``.
    :param args: Parsed tool arguments from the LLM, e.g.
        ``{"url": "https://example.com"}``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Current session id, e.g. ``"conv_abc123"``.
    :param agent_spec: The session's agent spec, whose sandbox can rule host Chrome out.
    :param harness: The harness the session runs; one that can't follow a routing change
        stays on the desktop app's browser.
    :returns: The server action-result JSON string, or a timeout/error JSON.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})
    from omnigent.runner.chrome_browser_agent import (
        HOST_CHROME_BROWSER_TOOLS,
        run_host_chrome_browser_action,
    )
    from omnigent.runner.chrome_browser_agent_routing import (
        host_chrome_browser_enabled,
        mac_chrome_eligible,
        session_browser_mode,
        watch_the_flag,
    )
    from omnigent.runner.chrome_browser_agent_watch import watch_generation

    # Taken before the awaits below: an off answer arriving during them refuses the call.
    admitted = watch_generation()

    # A host-owned Chrome is preferred: the user watches it from any client, with the
    # host's sign-ins. Tools it doesn't perform keep the desktop fallback.
    if tool_name in HOST_CHROME_BROWSER_TOOLS and await host_chrome_browser_enabled(
        server_client, agent_spec, harness=harness
    ):
        # The desktop app's switch, as the session recorded it, still limits the tools.
        mode = await session_browser_mode(server_client, conversation_id)
        output = await run_host_chrome_browser_action(
            tool_name, args, session_id=conversation_id, mode=mode, admitted=admitted
        )
        watch_the_flag(server_client)
        return _browser_screenshot_output(output) if tool_name == "browser_screenshot" else output

    # Strip the ``browser_`` prefix so the wire ``action`` matches the
    # frozen contract (navigate / snapshot / click / type / screenshot).
    action = tool_name[len("browser_") :]
    request: _JsonObject = {"action": action, "args": args}
    # Sent only when true, so an ineligible action's request is unchanged.
    if await mac_chrome_eligible(server_client, agent_spec, harness=harness):
        request["mac_chrome_eligible"] = True
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/browser/action_request",
            json=request,
            timeout=_BROWSER_ACTION_TIMEOUT,
        )
    except httpx.ReadTimeout:
        # The server should return its own clean timeout JSON well before this
        # fires (read(60) > server await(30)); this is the belt-and-suspenders
        # path if the server itself stalls.
        return _BROWSER_TIMEOUT_ERROR
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"{tool_name} failed: {type(exc).__name__}: {exc}"})
    if resp.status_code >= 400:
        return json.dumps({"error": f"{tool_name} returned {resp.status_code}: {resp.text[:200]}"})
    if tool_name == "browser_screenshot":
        return _browser_screenshot_output(resp.text)
    return resp.text


def _browser_screenshot_output(output: str) -> str:
    """Carry a successful browser data URL through the shared image transport."""
    try:
        result = json.loads(output)
    except ValueError:
        return output
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or classify_tool_result(result).status != ToolCallStatus.SUCCESS
    ):
        return output
    data_url = result.get("data_url")
    if not isinstance(data_url, str):
        return output
    match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+);base64,([\s\S]+)", data_url)
    if match is None:
        return output
    media_type, data = match.groups()
    canonical = native_image_payload(data, media_type)
    if canonical is None:
        return output
    metadata = {key: value for key, value in result.items() if key != "data_url"}
    return encode_mcp_image_result(
        [
            {"type": "text", "text": json.dumps(metadata)},
            {"type": "image", "mimeType": media_type, "data": canonical},
        ],
        is_error=False,
    )


async def _execute_policy_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``sys_add_policy`` and ``sys_policy_registry``.

    ``sys_policy_registry`` proxies ``GET /v1/policy-registry`` so the
    agent can browse available builtin policies before picking one.

    ``sys_add_policy`` proxies ``POST /v1/sessions/{id}/policies``.
    Two modes: (1) CEL expression — ``expression`` + ``reason`` are
    translated into the ``cel_policy`` builtin factory; (2) builtin —
    ``handler`` + ``factory_params`` are forwarded as-is.

    :param tool_name: ``"sys_add_policy"`` or ``"sys_policy_registry"``.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param conversation_id: Current session id, e.g.
        ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})

    if tool_name == "sys_policy_registry":
        return await _execute_list_policies(server_client)

    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})

    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})

    return await _execute_add_policy(args, conversation_id, server_client)


async def _execute_list_policies(
    server_client: httpx.AsyncClient,
) -> str:
    """
    Proxy ``GET /v1/policy-registry`` and return the list.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON string with the policy registry entries.
    """
    try:
        resp = await server_client.get("/v1/policy-registry", timeout=30.0)
        if resp.status_code != 200:
            return json.dumps({"error": f"server returned {resp.status_code}"})
        data = resp.json().get("data", [])
        return json.dumps({"policies": data})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_policy_registry failed: {exc}"})


async def _execute_add_policy(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Proxy ``POST /v1/sessions/{id}/policies`` to create a policy.

    Forwards ``handler`` and ``factory_params`` from the tool
    arguments directly to the session policy API as
    ``type="python"``.

    :param args: Parsed tool arguments from the LLM.
    :param conversation_id: Current session id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON string — created policy or error.
    """
    handler = args.get("handler")
    if not handler:
        return json.dumps(
            {"error": "sys_add_policy requires 'handler' (dotted path from sys_policy_registry)"}
        )
    payload: _JsonObject = {
        "name": args.get("name", ""),
        "type": "python",
        "handler": handler,
    }
    fp = args.get("factory_params")
    if fp is not None:
        payload["factory_params"] = fp

    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/policies",
            json=payload,
            timeout=30.0,
        )
        if resp.status_code not in (200, 201):
            body = resp.text[:500]
            return json.dumps(
                {
                    "error": f"server returned {resp.status_code}",
                    "details": body,
                }
            )
        result = resp.json()
        return json.dumps(
            {
                "policy_id": result.get("id"),
                "name": result.get("name"),
                "type": result.get("type"),
                "handler": result.get("handler"),
                "enabled": result.get("enabled"),
                "message": f"Policy '{result.get('name')}' created successfully.",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_add_policy failed: {exc}"})


# Fields the create tool forwards to POST /v1/scheduled-tasks.
_SCHEDULED_TASK_CREATE_FIELDS = (
    "name",
    "prompt",
    "rrule",
    "trigger_config",
    "agent_id",
    "timezone",
    "model_override",
    "reasoning_effort",
    "permission_mode",
    "max_cost_usd",
    "max_retries",
    "overlap_mode",
    "mcp_services",
    "session_mode",
    "session_id",
    "workspace",
    "host_id",
    "execution_target",
    "project_id",
    "workflow_id",
    "workflow_details",
)
# Fields the update tool forwards to PATCH /v1/scheduled-tasks/{id}.
_SCHEDULED_TASK_UPDATE_FIELDS = (
    "name",
    "prompt",
    "rrule",
    "trigger_config",
    "agent_id",
    "timezone",
    "model_override",
    "reasoning_effort",
    "permission_mode",
    "mcp_services",
    "max_cost_usd",
    "max_retries",
    "overlap_mode",
    "session_mode",
    "session_id",
    "workspace",
    "host_id",
    "execution_target",
    "state",
    "project_id",
    "workflow_id",
    "workflow_details",
)
# Fields sys_trigger_subscription_update forwards to trigger-subscription PATCH.
_TRIGGER_SUBSCRIPTION_UPDATE_FIELDS = (
    "events",
    "agent_ids",
    "project_ids",
    "session_ids",
    "created_by_session_id",
    "labels",
    "title_contains",
    "muted_session_ids",
    "mute_session_ids",
    "unmute_session_ids",
)
_RETRIES_TURNED_OFF = (
    "has automatic retries turned off; omit max_retries, or send 0, which on an update "
    "clears the number the task has saved"
)
# Optional fields an older server forbids, the ``/v1/info`` flag that admits
# them, and how to retry without them.
_SCHEDULED_TASK_GATED_FIELDS = (
    (
        ("session_mode", "session_id"),
        "scheduled_task_session_modes",
        "does not support session_mode or session_id; omit them to start a new "
        "session on every run",
    ),
    (
        ("mcp_services",),
        "scheduled_task_mcp_services",
        "does not support mcp_services; omit it to start runs without MCP services",
    ),
    (
        ("workflow_id", "workflow_details"),
        "scheduled_task_workflow_id",
        "does not support workflow_id; to run a saved workflow, retry with the prompt "
        "exactly '/workflow Run the saved workflow \"<name>\" (ID <id>).', optionally "
        "followed by a blank line and this run's details",
    ),
    (
        ("max_retries",),
        "scheduled_task_retries",
        "does not support max_retries; omit it: a new task then runs without automatic "
        "retries, and an update keeps the number the task has",
    ),
    (
        ("trigger_config",),
        "scheduled_task_session_triggers",
        "does not support event triggers (trigger_config); use a schedule (rrule) instead",
    ),
)


# Optional fields whose values an older server may not accept, and the ``/v1/info`` list
# of the values it does.
_SCHEDULED_TASK_GATED_VALUES = (("overlap_mode", "scheduled_task_overlap_modes"),)


async def _scheduled_task_session_fields_refusal(
    get_info: Callable[[], Awaitable[httpx.Response]],
    tool_name: str,
    payload: _JsonObject,
) -> str | None:
    """An error for optional fields this server would reject, or ``None`` to send them.

    An older server forbids unknown fields, so the payload would fail with a 422
    that does not say why. Asked only when the call carries one of the fields; an
    unreadable ``/v1/info`` counts as unsupported, as for task projects.
    """
    gated = [
        (capability, reason)
        for fields, capability, reason in _SCHEDULED_TASK_GATED_FIELDS
        if any(field in payload for field in fields)
    ]
    gated_values = [
        (field, capability)
        for field, capability in _SCHEDULED_TASK_GATED_VALUES
        if field in payload
    ]
    if not gated and not gated_values:
        return None
    info = await get_info()
    advertised = info.json() if info.status_code < 400 else {}
    for capability, reason in gated:
        if advertised.get(capability) is True:
            continue
        if capability == "scheduled_task_retries" and advertised.get(capability) is False:
            # The server knows the field and has retries turned off: it still takes 0,
            # which clears the number a task has saved.
            if type(payload.get("max_retries")) is int and payload["max_retries"] == 0:
                continue
            reason = _RETRIES_TURNED_OFF
        return json.dumps({"error": f"{tool_name}: this Omnigent server {reason}"})
    for field, capability in gated_values:
        accepted = advertised.get(capability)
        if not isinstance(accepted, list) or not accepted:
            return json.dumps(
                {"error": f"{tool_name}: this Omnigent server does not support {field}; omit it"}
            )
        if payload[field] not in accepted:
            return json.dumps(
                {
                    "error": f"{tool_name}: this Omnigent server does not support {field} "
                    f"{payload[field]!r}; it accepts {', '.join(map(repr, accepted))}"
                }
            )
    return None


def _scheduled_task_url(task_id: object) -> str | None:
    """Return a safe scheduled-task URL path for a task id, lowercasing a hex UUID."""
    canonical = canonical_scheduled_task_id(task_id)
    return f"/v1/scheduled-tasks/{canonical}" if canonical is not None else None


async def _project_id_for_name(
    server_client: httpx.AsyncClient, name: str, *, headers: dict[str, str] | None = None
) -> str:
    """
    Return the id of the caller's project named *name*, creating it if missing.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param name: The project name, e.g. ``"nightly triage"``.
    :param headers: Extra headers for the create request, e.g. the orchestration source.
    :returns: The project id.
    :raises ValueError: If the name is blank or the project can't be resolved.
    """
    from omnigent.runner.session_projects import resolve_project_id

    project_id, _created = await resolve_project_id(server_client, name, headers=headers)
    return project_id


async def _default_automation_project_id(
    server_client: httpx.AsyncClient,
    get_info: Callable[[], Awaitable[httpx.Response]],
    *,
    headers: dict[str, str] | None,
) -> str | None:
    """
    Return the default automation project's id for a create that names no project.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param get_info: Reads the server's cached ``/v1/info`` response.
    :param headers: Extra headers for the create request, e.g. the orchestration source.
    :returns: The project id, creating the project if missing, or ``None`` when the
        server files no automations into projects.
    :raises ValueError: If the project can't be resolved.
    """
    try:
        info = await get_info()
        advertised = info.json() if info.status_code < 400 else {}
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(advertised, dict) or advertised.get("scheduled_task_projects") is not True:
        return None
    return await _project_id_for_name(
        server_client, DEFAULT_AUTOMATION_PROJECT_NAME, headers=headers
    )


def _reminder_may_exist(tool_name: str, problem: str, *, details: str | None = None) -> str:
    """An error for a create that may have been saved, so a retry doesn't duplicate it."""
    error: dict[str, str] = {
        "error": f"{tool_name}: {problem}. It may still have been created: check "
        "sys_scheduled_task_list for a 'Reminder: ...' automation before setting it again."
    }
    if details is not None:
        error["details"] = details
    return json.dumps(error)


_REMINDER_SESSION_PARAMS = {
    "include_items": "false",
    "include_usage": "false",
    "include_liveness": "false",
    "include_live_status": "false",
}


async def _reminder_schedule_mismatch(
    server_client: httpx.AsyncClient, task: _JsonObject, when: datetime
) -> str | None:
    """
    An error for a reminder the server scheduled at another time, or ``None``.

    The server already refuses a mismatched ``first_run_at``; this guards against
    one that ignored it. The wrong task is deleted, and its id is reported if the
    delete fails, so a reminder never silently fires a year late.
    """
    raw_next = task.get("next_run_at")
    try:
        scheduled = datetime.fromisoformat(raw_next) if isinstance(raw_next, str) else None
    except ValueError:
        scheduled = None
    if scheduled is not None and scheduled == when:
        return None
    task_id = task.get("id")
    problem = (
        f"sys_reminder_set: the server scheduled the reminder for {raw_next}, "
        f"not {when.isoformat()}"
    )
    task_url = _scheduled_task_url(task_id)
    if task_url is None:
        return json.dumps({"error": f"{problem}; it returned no task id to delete"})
    try:
        deleted = await server_client.delete(task_url, timeout=30.0)
        removed = deleted.status_code < 400
    except Exception:  # noqa: BLE001
        removed = False
    if removed:
        return json.dumps({"error": f"{problem}, so it was deleted; set it again"})
    return json.dumps(
        {
            "error": f"{problem}, and deleting it failed; delete it with "
            "sys_scheduled_task_delete",
            "scheduled_task_id": task_id,
        }
    )


async def _execute_reminder_set(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
) -> str:
    """
    Create a one-time scheduled task that sends a message into this session.

    The task continues the calling session with the session's own agent, so the
    reminder arrives as a new turn there. It needs a server whose scheduler counts
    ``COUNT`` from creation, which ``/v1/info`` advertises as
    ``scheduled_task_one_time``; elsewhere the call is refused before anything is
    created.

    :param args: Parsed ``sys_reminder_set`` arguments: ``message``, an optional
        ``title``, plus ``at`` or ``delay_seconds``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session, e.g. ``"conv_abc123"``.
    :returns: Tool output JSON with the new ``scheduled_task_id`` and fire time.
    """
    tool_name = "sys_reminder_set"
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session"})
    message = args.get("message")
    if not isinstance(message, str) or not message.strip():
        return json.dumps({"error": f"{tool_name}: message must be a non-empty string"})
    title = reminder_title(args.get("title"))
    when = resolve_reminder_time(args, datetime.now(UTC))
    if isinstance(when, str):
        return json.dumps({"error": f"{tool_name}: {when}"})
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        if info.status_code >= 400 or info.json().get("scheduled_task_one_time") is not True:
            return json.dumps(
                {
                    "error": f"{tool_name}: this Omnigent server does not support one-time "
                    "reminders; use sys_timer_set if it is enabled, or a recurring "
                    "sys_scheduled_task_create task"
                }
            )
        # Only the agent id is needed, so skip the transcript, usage and live probes.
        session = await server_client.get(
            _session_url(conversation_id), params=_REMINDER_SESSION_PARAMS, timeout=30.0
        )
        if session.status_code >= 400:
            return json.dumps(
                {
                    "error": f"{tool_name}: could not read this session "
                    f"(server returned {session.status_code})",
                    "details": session.text[:1000],
                }
            )
        snapshot = _string_object_dict(session.json()) or {}
        agent_id = snapshot.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            return json.dumps({"error": f"{tool_name}: this session has no agent to remind"})
        if snapshot.get("side_chat_parent_id"):
            # A side chat runs on its source's runner, which a reminder can't wake
            # once it has stopped, so the reminder could fail unseen.
            return json.dumps(
                {
                    "error": f"{tool_name}: reminders can't be set from a side chat; "
                    "set it in the session the side chat belongs to"
                }
            )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})
    try:
        resp = await server_client.post(
            "/v1/scheduled-tasks",
            json={
                "name": reminder_name(message, title),
                "prompt": reminder_prompt(message, when, title),
                "rrule": reminder_rrule(when),
                "timezone": "UTC",
                "agent_id": agent_id,
                # A continued session keeps its own permission mode.
                "permission_mode": None,
                "session_mode": "continue",
                "session_id": conversation_id,
                "kind": "reminder",
                # The server refuses the task unless its first run is this minute,
                # so a request that arrives late can't move to next year's match.
                "first_run_at": int(when.timestamp()),
            },
            timeout=30.0,
            headers={
                ORCHESTRATION_SOURCE_HEADER: conversation_id,
                "x-omnigent-automation-source": "agent",
            },
        )
    except Exception as exc:  # noqa: BLE001
        # The server may have saved the reminder before its response was lost.
        return _reminder_may_exist(tool_name, f"the request to create the reminder failed ({exc})")
    if resp.status_code >= 500:
        # A gateway can answer 502 or 504 after the server saved the task.
        return _reminder_may_exist(
            tool_name, f"the server returned {resp.status_code}", details=resp.text[:1000]
        )
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    try:
        task = _string_object_dict(resp.json()) or {}
    except ValueError:
        # Accepted, but the body can't be read: the reminder likely exists.
        return _reminder_may_exist(tool_name, "the server's reply to the create was unreadable")
    mismatch = await _reminder_schedule_mismatch(server_client, task, when)
    if mismatch is not None:
        return mismatch
    return json.dumps(
        {
            "status": "scheduled",
            "scheduled_task_id": task.get("id"),
            "fire_at": when.isoformat(),
            "next_run_at": task.get("next_run_at"),
            "message": message,
            "cancel_with": "sys_scheduled_task_delete",
            **({"title": title} if title is not None else {}),
        }
    )


# A listed prompt is cut to this; listing one task by id returns its whole prompt.
_SCHEDULED_TASK_PROMPT_PREVIEW_CHARS = 300


async def _execute_scheduled_task_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
    guarded_task_change: bool = False,
) -> str:
    """
    Runner-local handler for the ``sys_scheduled_task_*`` family.

    The runner has no in-process ScheduledTaskStore, so these tools proxy the
    Omnigent server's ``/v1/scheduled-tasks`` REST endpoints over
    ``server_client`` — same posture as :func:`_execute_policy_tool` /
    :func:`_execute_session_query_tool`. Ownership + RRULE validation are
    enforced server-side.

    :param tool_name: One of the ``sys_scheduled_task_*`` names.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: Session whose approved tool call is being dispatched.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    if tool_name == "sys_reminder_set":
        return await _execute_reminder_set(
            args, server_client=server_client, conversation_id=conversation_id
        )
    # Older servers must reject guarded writes instead of silently ignoring a new header.
    guard_suffix = "/guarded" if guarded_task_change else ""
    if tool_name in ("sys_scheduled_task_create", "sys_scheduled_task_update"):
        action = "create" if tool_name == "sys_scheduled_task_create" else "update"
        error = scheduled_task_review_error(
            args, action=action, require_complete=not (action == "update" and guarded_task_change)
        )
        if error:
            return json.dumps({"error": f"{tool_name}: {error}"})
    if "project_name" in args and "project_id" in args:
        return json.dumps({"error": f"{tool_name}: set project_id or project_name, not both"})
    raw_project_name = args.get("project_name")
    if "project_name" in args and not isinstance(raw_project_name, str):
        return json.dumps(
            {"error": f"{tool_name}: project_name must be a string; use project_id: null to clear"}
        )
    project_name = raw_project_name if isinstance(raw_project_name, str) else None
    # A create's null project_id only opts out of the default project, which any server accepts.
    create_without_project = (
        tool_name == "sys_scheduled_task_create"
        and "project_id" in args
        and args["project_id"] is None
    )
    wants_project = (
        tool_name in ("sys_scheduled_task_create", "sys_scheduled_task_update")
        and ("project_name" in args or "project_id" in args)
        and not create_without_project
    )
    mutation_headers = (
        {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id is not None else None
    )

    info: httpx.Response | httpx.HTTPError | None = None

    async def get_server_info() -> httpx.Response:
        nonlocal info
        if info is None:
            try:
                info = await server_client.get("/v1/info", timeout=30.0)
            except httpx.HTTPError as exc:
                info = exc
        if isinstance(info, httpx.HTTPError):
            raise info
        return info

    try:
        if wants_project:
            # Older servers reject the field; refuse before creating a project for it.
            project_info = await get_server_info()
            if (
                project_info.status_code >= 400
                or project_info.json().get("scheduled_task_projects") is not True
            ):
                return json.dumps(
                    {
                        "error": f"{tool_name}: this server does not support automation "
                        "projects; retry without project_name or project_id"
                    }
                )
        if tool_name == "sys_scheduled_task_list" and args.get("scheduled_task_id") is not None:
            task_url = _scheduled_task_url(args["scheduled_task_id"])
            if task_url is None:
                return json.dumps(
                    {
                        "error": f"{tool_name}: scheduled_task_id must be an id "
                        "from sys_scheduled_task_list"
                    }
                )
            resp = await server_client.get(task_url, headers=mutation_headers, timeout=30.0)
        elif tool_name == "sys_scheduled_task_list":
            # Includes reminders, which the list leaves out by default, so an agent
            # can find one to cancel.
            resp = await server_client.get(
                "/v1/scheduled-tasks",
                params={
                    "kind": "all",
                    **({"after": cast(str, args["cursor"])} if args.get("cursor") else {}),
                },
                headers=mutation_headers,
                timeout=30.0,
            )
        elif tool_name == "sys_scheduled_task_create":
            payload = {k: args[k] for k in _SCHEDULED_TASK_CREATE_FIELDS if k in args}
            refusal = await _scheduled_task_session_fields_refusal(
                get_server_info, tool_name, payload
            )
            if refusal is not None:
                return refusal
            if payload.get("timezone") is None:
                try:
                    timezone_info = await get_server_info()
                    advertised = timezone_info.json() if timezone_info.status_code < 400 else {}
                except (httpx.HTTPError, ValueError):
                    advertised = {}
                if (
                    isinstance(advertised, dict)
                    and advertised.get("scheduled_task_default_timezone") is True
                ):
                    payload["timezone"] = None
                else:
                    # Older servers reject null; retain their omitted-field UTC default.
                    payload.pop("timezone", None)
            if project_name is not None:
                payload["project_id"] = await _project_id_for_name(
                    server_client, project_name, headers=mutation_headers
                )
            elif create_without_project:
                payload.pop("project_id")
            elif create_uses_default_automation_project(args):
                try:
                    default_project = await _default_automation_project_id(
                        server_client, get_server_info, headers=mutation_headers
                    )
                except (httpx.HTTPError, ValueError) as exc:
                    return json.dumps(
                        {
                            "error": f"{tool_name}: could not file it into the default "
                            f"{DEFAULT_AUTOMATION_PROJECT_NAME!r} project ({exc}). Nothing "
                            "was scheduled. Retry with project_name, or with project_id: "
                            "null for no project."
                        }
                    )
                if default_project is not None:
                    payload["project_id"] = default_project
            resp = await server_client.post(
                f"/v1/scheduled-tasks{guard_suffix}",
                json=payload,
                timeout=30.0,
                headers={**(mutation_headers or {}), "x-omnigent-automation-source": "agent"},
            )
        elif tool_name == "sys_trigger_subscription_update":
            if conversation_id is None:
                return json.dumps(
                    {
                        "error": f"{tool_name} requires a live session context so the server "
                        "can bind the update to the trigger continuing this session"
                    }
                )
            payload = {k: args[k] for k in _TRIGGER_SUBSCRIPTION_UPDATE_FIELDS if k in args}
            if not payload:
                return json.dumps(
                    {
                        "error": f"{tool_name}: provide at least one filter or mute field "
                        "(e.g. mute_session_ids, unmute_session_ids, events, project_ids)"
                    }
                )
            trigger_info = await get_server_info()
            if (
                trigger_info.status_code >= 400
                or trigger_info.json().get("scheduled_task_session_triggers") is not True
            ):
                return json.dumps(
                    {
                        "error": f"{tool_name}: this server does not enable omnigent event "
                        "triggers (scheduled_task_session_triggers)"
                    }
                )
            task_id = args.get("scheduled_task_id")
            task_url = _scheduled_task_url(task_id)
            if task_url is None:
                return json.dumps(
                    {
                        "error": f"{tool_name} requires a scheduled_task_id "
                        "from sys_scheduled_task_list"
                    }
                )
            resp = await server_client.patch(
                f"{task_url}/trigger-subscription",
                json=payload,
                headers=mutation_headers,
                timeout=30.0,
            )
        elif tool_name in ("sys_scheduled_task_update", "sys_scheduled_task_delete"):
            task_id = args.get("scheduled_task_id")
            if not task_id:
                return json.dumps({"error": f"{tool_name} requires 'scheduled_task_id'"})
            task_url = _scheduled_task_url(task_id)
            if task_url is None:
                return json.dumps(
                    {
                        "error": f"{tool_name} requires a scheduled_task_id "
                        "from sys_scheduled_task_list"
                    }
                )
            if tool_name == "sys_scheduled_task_delete":
                resp = await server_client.delete(task_url, headers=mutation_headers, timeout=30.0)
            else:
                payload = {k: args[k] for k in _SCHEDULED_TASK_UPDATE_FIELDS if k in args}
                refusal = await _scheduled_task_session_fields_refusal(
                    get_server_info, tool_name, payload
                )
                if refusal is not None:
                    return refusal
                resp = None
                if project_name is not None:
                    # Confirm the task first so a bad id doesn't leave a new project behind.
                    existing = await server_client.get(
                        task_url, headers=mutation_headers, timeout=30.0
                    )
                    if existing.status_code >= 400:
                        resp = existing
                    else:
                        payload["project_id"] = await _project_id_for_name(
                            server_client, project_name, headers=mutation_headers
                        )
                if resp is None:
                    resp = await server_client.patch(
                        task_url + guard_suffix,
                        json=payload,
                        headers=mutation_headers,
                        timeout=30.0,
                    )
        else:  # pragma: no cover — routing guarantees a known name
            return json.dumps({"error": f"unknown scheduled-task tool {tool_name!r}"})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})

    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    if tool_name == "sys_scheduled_task_list" and args.get("scheduled_task_id") is None:
        return json.dumps(_with_prompt_previews(resp.json()))
    return json.dumps(resp.json())


def _with_prompt_previews(listing: object) -> object:
    """Replace each listed task's prompt with a bounded preview and whether it was cut."""
    if not isinstance(listing, dict) or not isinstance(listing.get("scheduled_tasks"), list):
        return listing
    tasks: list[object] = []
    for task in listing["scheduled_tasks"]:
        if isinstance(task, dict) and isinstance(task.get("prompt"), str):
            prompt = task["prompt"]
            summary = {key: value for key, value in task.items() if key != "prompt"}
            summary["prompt_preview"] = prompt[:_SCHEDULED_TASK_PROMPT_PREVIEW_CHARS]
            summary["prompt_truncated"] = len(prompt) > _SCHEDULED_TASK_PROMPT_PREVIEW_CHARS
            task = summary
        tasks.append(task)
    return {**listing, "scheduled_tasks": tasks}


# Item fields sys_user_inbox_list returns; the full body stays in the Inbox.
_USER_INBOX_LIST_FIELDS = (
    "id",
    "created_at",
    "kind",
    "title",
    "topic",
    "links",
    "status",
    "resolution",
    "resolution_action",
    "feedback_text",
    "expires_at",
)
_USER_INBOX_BODY_PREVIEW_CHARS = 300
_USER_INBOX_LIST_PAGE = 100
_USER_INBOX_LIST_MAX_PAGES = 3


# Told to the agent when an older server could not take ``target`` on actions.
_USER_INBOX_TARGET_UNSUPPORTED_NOTE = (
    "This server does not support action targets, so the item was posted without them: "
    "every action button opens a new session prefilled with its prompt instead of replying "
    "to this session."
)


def _rejects_action_target_only(resp: httpx.Response) -> bool:
    """
    Return whether every 422 validation error rejects only an action's ``target`` field.

    :param resp: The server's response to the post.
    :returns: ``True`` when every validation error is the ``target`` extra field.
    """
    if resp.status_code != 422:
        return False
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return False
    if not isinstance(detail, list) or not detail:
        return False
    for error in detail:
        loc = error.get("loc") if isinstance(error, dict) else None
        if not (
            isinstance(error, dict)
            and error.get("type") == "extra_forbidden"
            and isinstance(loc, list)
            and len(loc) == 4
            and loc[0] == "body"
            and loc[1] == "actions"
            and isinstance(loc[2], int)
            and loc[3] == "target"
        ):
            return False
    return True


async def _execute_user_inbox_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """
    Runner-local handler for the owner-Inbox tools.

    Proxies the server's ``/v1/inbox/items`` endpoints. Writes carry the
    session as the orchestration source, which the server requires and
    checks against this runner.

    :param tool_name: The owner-Inbox tool to dispatch.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: Session whose tool call is being dispatched.
    :returns: Tool output JSON string.
    """
    from omnigent.tools.builtins.user_inbox import USER_INBOX_LIST_WINDOW_DAYS

    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})

    def _server_error(resp: httpx.Response) -> str:
        if message := _omnigent_error_message(resp):
            return json.dumps({"error": message})
        if resp.status_code in (404, 405):
            return json.dumps(
                {
                    "error": f"{tool_name}: this server does not support this Inbox operation "
                    "(the user_inbox feature is off or the server is older)"
                }
            )
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:500]}
        )

    try:
        if tool_name in ("sys_user_inbox_post", "sys_user_inbox_withdraw"):
            if conversation_id is None:
                return json.dumps({"error": f"{tool_name} requires a session"})
            post_headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}
            if tool_name == "sys_user_inbox_withdraw":
                item_id = args.get("item_id")
                if not isinstance(item_id, str) or not re.fullmatch(r"[0-9a-f]{32}", item_id):
                    return json.dumps({"error": "item_id must be a 32-character lowercase hex ID"})
                resp = await wait_out_rate_limits(
                    lambda: server_client.post(
                        f"/v1/inbox/items/{item_id}/withdraw", headers=post_headers, timeout=30.0
                    )
                )
                return _server_error(resp) if resp.status_code >= 400 else json.dumps(resp.json())
            resp = await wait_out_rate_limits(
                lambda: server_client.post(
                    "/v1/inbox/items", json=args, headers=post_headers, timeout=30.0
                )
            )
            note: str | None = None
            actions = args.get("actions")
            if (
                resp.status_code == 422
                and isinstance(actions, list)
                and any(isinstance(a, dict) and "target" in a for a in actions)
                and _rejects_action_target_only(resp)
            ):
                # An older server: retry once with plain new-session buttons.
                stripped = {
                    **args,
                    "actions": [
                        {k: v for k, v in a.items() if k != "target"} if isinstance(a, dict) else a
                        for a in actions
                    ],
                }
                resp = await wait_out_rate_limits(
                    lambda: server_client.post(
                        "/v1/inbox/items", json=stripped, headers=post_headers, timeout=30.0
                    )
                )
                note = _USER_INBOX_TARGET_UNSUPPORTED_NOTE
            if resp.status_code >= 400:
                return _server_error(resp)
            reply = resp.json()
            if note is not None and isinstance(reply, dict):
                reply = {**reply, "note": note}
            return json.dumps(reply)
        created_after = int(time.time()) - USER_INBOX_LIST_WINDOW_DAYS * 86_400
        items: list[_JsonObject] = []
        cursor: str | None = None
        for _ in range(_USER_INBOX_LIST_MAX_PAGES):
            params: dict[str, str | int] = {
                "created_after": created_after,
                "limit": _USER_INBOX_LIST_PAGE,
            }
            if cursor is not None:
                params["after"] = cursor
            resp = await wait_out_rate_limits(
                functools.partial(
                    server_client.get, "/v1/inbox/items", params=params, timeout=30.0
                )
            )
            if resp.status_code >= 400:
                return _server_error(resp)
            page = resp.json()
            for item in page.get("data", []):
                summary = {field: item.get(field) for field in _USER_INBOX_LIST_FIELDS}
                summary["body_preview"] = str(item.get("body_md") or "")[
                    :_USER_INBOX_BODY_PREVIEW_CHARS
                ]
                summary["action_labels"] = [
                    action.get("label") for action in item.get("actions") or []
                ]
                items.append(summary)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return json.dumps(
            {
                "items": items,
                "window_days": USER_INBOX_LIST_WINDOW_DAYS,
                # More items exist than were read; the oldest are not listed.
                "truncated": bool(cursor),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})


# Servers (or tool calls) known to expose ``/v1/memory``, so a turn pays for the
# ``/v1/info`` probe once per connection rather than once per tool call.
_memory_capable_clients: weakref.WeakSet[httpx.AsyncClient] = weakref.WeakSet()
_MEMORY_UNAVAILABLE = (
    "long-term memory is not available on this server (it is disabled or too old); "
    "continue without it"
)


async def _server_has_memory(server_client: httpx.AsyncClient) -> bool:
    """
    Whether the server advertises ``memory`` in ``/v1/info``.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True`` when ``/v1/memory`` is mounted and enabled.
    """
    if server_client in _memory_capable_clients:
        return True
    # Concurrent callers with this timeout (a launch's prefetch and its own check) share a read.
    info = await read_server_info_response(server_client, timeout=30.0)
    if info.status_code >= 400 or info.json().get("memory") is not True:
        return False
    _memory_capable_clients.add(server_client)
    return True


async def _execute_memory_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
) -> str:
    """
    Runner-local handler for the ``memory_*`` family.

    Proxies the Omnigent server's ``/v1/memory`` REST endpoints over
    ``server_client``. The calling session rides in the orchestration-source
    header so the server can check it is the owner's, private, and bound to this
    runner; the owner of the memory is derived there, never from the arguments.

    :param tool_name: One of the ``memory_*`` names.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: Session whose tool call is being dispatched.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None
    raw_path = args.get("path")
    if tool_name in ("memory_get", "memory_write", "memory_delete") and not isinstance(
        raw_path, str
    ):
        return json.dumps({"error": f"{tool_name} requires a string 'path'"})
    path = raw_path if isinstance(raw_path, str) else ""
    try:
        if not await _server_has_memory(server_client):
            return json.dumps({"error": _MEMORY_UNAVAILABLE})
        if tool_name == "memory_search":
            payload = {k: args[k] for k in ("query", "path_prefix", "limit") if k in args}
            resp = await server_client.post(
                "/v1/memory/search", json=payload, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_get":
            resp = await server_client.get(
                "/v1/memory/entry", params={"path": path}, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_list":
            params: dict[str, str] = {}
            prefix = args.get("path_prefix")
            if isinstance(prefix, str):
                params["prefix"] = prefix
            page_token = args.get("page_token")
            if isinstance(page_token, str) and page_token:
                params["page_token"] = page_token
            resp = await server_client.get(
                "/v1/memory/entries", params=params or None, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_write":
            payload = {k: args[k] for k in ("path", "content", "description") if k in args}
            resp = await server_client.put(
                "/v1/memory/entry", json=payload, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_delete":
            resp = await server_client.delete(
                "/v1/memory/entry", params={"path": path}, headers=headers, timeout=30.0
            )
        else:  # pragma: no cover — routing guarantees a known name
            return json.dumps({"error": f"unknown memory tool {tool_name!r}"})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})

    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:500]}
        )
    return json.dumps(_with_memory_dates(resp.json()))


def _with_memory_dates(value: object) -> object:
    """
    Show a memory result's Unix timestamps as UTC dates, e.g. ``"2026-11-15"``.

    A date tells the model how old a memory is; an epoch number does not.

    :param value: A decoded ``/v1/memory`` response.
    :returns: The same structure with ``created_at`` and ``updated_at`` as dates.
    """
    if isinstance(value, list):
        return [_with_memory_dates(item) for item in value]
    if not isinstance(value, dict):
        return value
    converted: dict[str, object] = {}
    for key, item in value.items():
        if key in ("created_at", "updated_at") and type(item) is int and item >= 0:
            try:
                converted[key] = datetime.fromtimestamp(item, UTC).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                converted[key] = item
        else:
            converted[key] = _with_memory_dates(item)
    return converted


@dataclass
class _ParsedTitle:
    """
    A child-session title split into its agent + instance components.

    :param agent: The agent/tool segment, e.g. ``"researcher"`` or
        ``"claude-native-ui"``; ``None`` when the title has no colon
        (a top-level/legacy row that isn't a sub-agent).
    :param title: The instance label segment, e.g. ``"auth"`` or
        ``"1"``; ``None`` in the same no-colon case.
    """

    agent: str | None
    title: str | None


def _parse_session_title(raw_title: str | None, conversation_id: str | None) -> _ParsedTitle:
    """
    Split a child-session title into agent + instance label.

    Mirrors the server's ``_child_session_summary_from_conversation``
    parse: the canonical ``"<agent>:<title>"`` form written by
    ``sys_session_send``, plus the 3-segment ``"ui:<agent>:<label>"``
    form written by the Web UI "Add agent" flow. Legacy closed suffixes
    are stripped before parsing so display/tool output stays human
    readable. Returns both fields ``None`` when the title has no colon
    (a top-level conversation that is not a sub-agent).

    :param raw_title: The conversation ``title``, e.g.
        ``"researcher:auth"`` or ``"ui:claude-native-ui:1"``; may be
        ``None``.
    :param conversation_id: The row's own id, which the legacy closed marker
        ends with, so the suffix is stripped for display. Required, so a caller
        can't silently skip the stripping; ``None`` only when the id is unknown.
    :returns: The parsed agent/title pair.
    """
    display_title = title_without_closed_marker(raw_title, conversation_id=conversation_id)
    if not display_title or ":" not in display_title:
        return _ParsedTitle(agent=None, title=None)
    head, _, tail = display_title.partition(":")
    if head == "ui" and ":" in tail:
        agent, _, label = tail.partition(":")
        return _ParsedTitle(agent=agent, title=label)
    return _ParsedTitle(agent=head, title=tail)


def _truncate_activity(
    text: str | None,
    *,
    max_chars: int = _ACTIVITY_MAX_CHARS,
    offset_chars: int = 0,
) -> str | None:
    """
    Return a bounded window of ``text`` to bound peek prompt size.

    :param text: The text to truncate, or ``None``.
    :param max_chars: Maximum characters retained before the marker.
    :param offset_chars: Characters skipped before the window.
    :returns: ``text[offset_chars : offset_chars + max_chars]`` with a
        ``" [truncated]"`` suffix when content remains past the window,
        or ``None`` when the input is ``None``.
    """
    if text is None:
        return None
    window = text[offset_chars : offset_chars + max_chars]
    if offset_chars + max_chars >= len(text):
        return window
    return window + " [truncated]"


def _text_from_api_content(content: object) -> str:
    """
    Join the text blocks of an API message ``content`` array.

    :param content: The ``content`` field of an API message item — a
        list of blocks like ``{"type": "output_text", "text": "..."}``.
    :returns: The concatenated text, or ``""`` when there is none.
    """
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return " ".join(parts)


def _project_api_item(
    item: _JsonObject,
    *,
    max_chars: int = _ACTIVITY_MAX_CHARS,
    offset_chars: int = 0,
) -> _JsonObject:
    """
    Project a REST API conversation item into the compact peek shape.

    Mirrors :func:`omnigent.tools.builtins.spawn._project_activity_item`
    but reads the API item JSON returned by
    ``GET /v1/sessions/{id}/items`` (``ConversationItem.to_api_dict()``)
    rather than the in-process entity, so the harness peek result reads
    the same as the in-process tool's.

    :param item: One API item dict from the items endpoint.
    :param max_chars: Maximum characters retained in each content field.
    :param offset_chars: Characters skipped from the start of each
        content field before the window is taken.
    :returns: A compact dict — ``{type, tool, args}`` for tool calls,
        ``{type, output}`` for tool results, ``{type, role, text}`` for
        messages, ``{type, code, message}`` for errors.
    """
    itype = _optional_string(item.get("type"))
    if itype == "function_call":
        return {
            "type": "function_call",
            "tool": _optional_string(item.get("name")),
            "args": _truncate_activity(
                _optional_string(item.get("arguments")),
                max_chars=max_chars,
                offset_chars=offset_chars,
            ),
        }
    if itype == "function_call_output":
        output = item.get("output")
        rendered = output if isinstance(output, str) else json.dumps(output)
        return {
            "type": "function_call_output",
            "output": _truncate_activity(rendered, max_chars=max_chars, offset_chars=offset_chars),
        }
    if itype == "message":
        return {
            "type": "message",
            "role": _optional_string(item.get("role")),
            "text": _truncate_activity(
                _text_from_api_content(item.get("content")),
                max_chars=max_chars,
                offset_chars=offset_chars,
            ),
        }
    if itype == "error":
        return {
            "type": "error",
            "code": _optional_string(item.get("code")),
            "message": _truncate_activity(
                _optional_string(item.get("message")),
                max_chars=max_chars,
                offset_chars=offset_chars,
            ),
        }
    return {"type": itype}


async def _execute_session_query_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Runner-local handler for ``sys_session_get_history`` / ``sys_session_list`` /
    ``sys_session_close``.

    The runner is a separate subprocess from the Omnigent server and has no
    in-process ``ConversationStore`` (same constraint as
    :func:`_execute_comment_tool`). These tools therefore dispatch to the
    Omnigent server's existing REST endpoints over ``server_client``:

    - ``sys_session_list`` → ``GET /v1/sessions/{caller}/child_sessions``
    - ``sys_session_get_history`` → ``GET /v1/sessions/{target}/items``
    - ``sys_session_get_info`` → ``GET /v1/sessions/{target}`` (plus
      best-effort runner connectivity and host readiness lookups)
    - ``sys_session_close`` → ``GET`` the target snapshot then ``PATCH
      /v1/sessions/{target}`` with a tombstoned title
    - ``sys_session_share`` → ``PUT /v1/sessions/{target}/permissions``
      with the grantee + numeric level

    Output shapes mirror the in-process tools in
    :mod:`omnigent.tools.builtins.spawn` so the LLM sees identical
    results regardless of executor. No new identity handling is
    introduced: access control is whatever the server already enforces
    on those endpoints for ``server_client`` — the same posture as
    :func:`_execute_subagent_tool`.

    :param tool_name: ``"sys_session_get_history"``, ``"sys_session_list"``,
        ``"sys_session_close"``, ``"sys_session_get_info"``, or
        ``"sys_session_share"``.
    :param arguments: JSON-encoded arguments string from the LLM, e.g.
        ``'{"conversation_id": "conv_abc123", "tail_items": 5}'``.
    :param conversation_id: The calling session id, e.g. ``"conv_root1"``;
        used as the parent for ``sys_session_list``.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        if unavailable (returns an error string).
    :param agent_spec: The session's :class:`AgentSpec`. Used only by
        ``sys_session_share`` to read the spec's
        ``agent_session_sharing:`` policy (the server can't see it, so
        the runner is the gate). ``None`` when no spec is available —
        sharing then fails closed.
    :returns: Tool output JSON string matching the in-process tool shape.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})

    if tool_name == "sys_session_list":
        project = args.get("project")
        if project is not None and not isinstance(project, str):
            return json.dumps({"error": "project must be a project name string"})
        agent_name = args.get("agent_name")
        include_archived = args.get("include_archived") is True
        visibility = args.get("visibility", _SESSION_LIST_DEFAULT_VISIBILITY)
        if visibility not in _SESSION_LIST_VISIBILITIES:
            return json.dumps(
                {
                    "error": (
                        "sys_session_list: visibility must be one of "
                        + ", ".join(repr(v) for v in _SESSION_LIST_VISIBILITIES)
                    )
                }
            )
        created_by_this_session = args.get("created_by_this_session") is True
        needs_user = args.get("needs_user") is True
        window = _discovery_list_window(
            args,
            tool_name,
            ("sessions",),
            _session_list_filters(
                agent_name,
                include_archived,
                visibility,
                project,
                created_by_this_session,
                needs_user,
            ),
        )
        if isinstance(window, str):
            return window
        limit, cursor_state, continued = window
        return await _session_list_via_rest(
            conversation_id,
            server_client,
            agent_name,
            include_archived=include_archived,
            visibility=visibility,
            project=project,
            created_by_this_session=created_by_this_session,
            needs_user=needs_user,
            limit=limit,
            cursor_state=cursor_state,
            continued=continued,
        )
    if tool_name == "sys_session_get_history":
        return await _session_get_history_via_rest(args, server_client)
    if tool_name == "sys_session_answer_question":
        try:
            response = await wait_out_rate_limits(
                lambda: server_client.post(
                    f"/v1/sessions/{conversation_id}/child-question-answer",
                    json=args,
                    headers={ORCHESTRATION_SOURCE_HEADER: conversation_id},
                    timeout=30.0,
                )
            )
            response.raise_for_status()
            return json.dumps(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            return json.dumps({"error": f"Child question answer failed: {exc}"})
    if tool_name == "sys_session_get_info":
        return await _session_get_info_via_rest(args, conversation_id, server_client)
    if tool_name == "sys_session_share":
        return await _session_share_via_rest(args, conversation_id, server_client, agent_spec)
    return await _session_close_via_rest(args, conversation_id, server_client)


async def _runner_online_or_none(
    runner_id: str | None,
    server_client: httpx.AsyncClient,
) -> bool | None:
    """
    Resolve a runner's live connectivity via ``GET /v1/runners/{id}/status``.

    Best-effort: returns ``None`` when no runner is bound or the status
    lookup fails, so ``sys_session_get_info`` degrades to "connectivity
    unknown" rather than erroring on a transient runner-status hiccup.

    :param runner_id: The session's bound runner id, or ``None``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True``/``False`` from the status endpoint, or ``None``
        when unbound or the lookup is inconclusive.
    """
    if not runner_id:
        return None
    try:
        resp = await server_client.get(f"/v1/runners/{runner_id}/status", timeout=30.0)
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code != 200:
        return None
    online = resp.json().get("online")
    return online if isinstance(online, bool) else None


async def _session_runner_online(
    snap: _JsonObject,
    server_client: httpx.AsyncClient,
) -> bool | None:
    """
    Report a session's runner connectivity, preferring the snapshot's liveness.

    The snapshot also counts a tunnel another replica holds, through the
    ``runner_last_seen`` stamp that replica refreshes. The status endpoint only
    sees the replica that answers it, so it is the fallback for a snapshot
    without liveness.

    :param snap: ``GET /v1/sessions/{id}?include_liveness=true`` body.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True``/``False``, or ``None`` when no runner is bound or
        connectivity is unknown.
    """
    runner_id = _optional_string(snap.get("runner_id"))
    if runner_id is None:
        return None
    online = snap.get("runner_online")
    if isinstance(online, bool):
        return online
    return await _runner_online_or_none(runner_id, server_client)


async def _host_harnesses_or_none(
    host_id: str | None,
    server_client: httpx.AsyncClient,
) -> _JsonObject | None:
    """Return the bound host's reported harness readiness, best-effort."""
    if not host_id:
        return None
    try:
        resp = await server_client.get(f"/v1/hosts/{host_id}", timeout=30.0)
        if resp.status_code != 200:
            return None
        readiness = resp.json().get("configured_harnesses")
    except Exception:  # noqa: BLE001
        return None
    return readiness if isinstance(readiness, dict) else None


async def _project_name_or_none(
    project_id: str | None,
    server_client: httpx.AsyncClient,
) -> str | None:
    """Return the name of the caller's project ``project_id``, best-effort."""
    if not project_id:
        return None
    try:
        resp = await server_client.get(
            f"/v1/projects/{_route_identifier(project_id, 'Project')}", timeout=30.0
        )
        if resp.status_code != 200:
            _logger.debug("Project %s name read returned HTTP %s", project_id, resp.status_code)
            return None
        return _optional_string(resp.json().get("name"))
    except Exception:
        _logger.debug("Project %s name read failed", project_id, exc_info=True)
        return None


_SESSION_USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)


def _session_usage_projection(snap: _JsonObject) -> _JsonObject | None:
    """
    Project a usage-inclusive session snapshot into ``sys_session_get_info``'s ``usage``.

    Token totals sum the per-model buckets the server reports; a bucket no
    model recorded stays ``None`` rather than reading as zero.

    :param snap: ``GET /v1/sessions/{id}?include_usage=true`` body, e.g.
        ``{"total_cost_usd": 0.42, "usage_by_model": {"m": {"input_tokens": 12}}}``.
    :returns: ``{"total_cost_usd", "cost_hidden", <token totals>, "by_model"}``,
        or ``None`` when the server skipped the usage aggregate.
    """
    if snap.get("usage_included") is False:
        return None
    raw_by_model = snap.get("usage_by_model")
    by_model = (
        {model: usage for model, usage in raw_by_model.items() if isinstance(usage, dict)}
        if isinstance(raw_by_model, dict)
        else {}
    )
    token_totals: dict[str, int | None] = {}
    for field in _SESSION_USAGE_TOKEN_FIELDS:
        counts = [usage.get(field) for usage in by_model.values()]
        recorded = [
            count for count in counts if isinstance(count, int) and not isinstance(count, bool)
        ]
        token_totals[field] = sum(recorded) if recorded else None
    cost = snap.get("total_cost_usd")
    return {
        # Null means unpriced or hidden by the operator, never a priced $0.
        "total_cost_usd": (
            float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
        ),
        "cost_hidden": snap.get("cost_hidden") is True,
        **token_totals,
        "by_model": by_model,
    }


def _session_turn_state(
    status: object, *, prompt_waiting: bool, background_waiting: bool = False
) -> str:
    """The ``turn_state`` :func:`_session_lifecycle_projection` describes."""
    if status == "failed":
        return "failed"
    if status not in ("idle", "running", "waiting"):
        return "unknown"
    if prompt_waiting:
        return "waiting_on_input"
    # A server may forward the raw status instead of collapsing it to
    # ``running`` plus the ``waiting`` flag.
    if status == "waiting" or (status == "running" and background_waiting):
        return "waiting_on_background"
    return str(status)


def _session_lifecycle_projection(
    snap: _JsonObject,
    pending: list[object],
    runner_online: bool | None,
) -> _JsonObject:
    """
    Project a session snapshot into ``sys_session_get_info``'s ``lifecycle``.

    An orchestrator can branch on two coarse states instead of deriving them
    from ``status``, ``waiting`` and the outstanding prompts:

    - ``turn_state``: ``idle`` (no turn), ``running`` (a turn is executing),
      ``waiting_on_input`` (a prompt is unanswered), ``waiting_on_background``
      (the turn ended, but sub-agents or workers it started are still running),
      ``failed`` (the last turn failed), or ``unknown`` (no recognizable
      status, which is never read as ``idle``). ``failed`` outranks an
      unanswered prompt, which outranks background work.
    - ``runner_state``: ``connected``, ``disconnected``, ``unbound`` (no runner
      is bound), or ``unknown`` (the connectivity lookup was inconclusive).

    Queued inputs don't change ``turn_state``: they are messages to the
    session, not questions from it, and ``pending_input_ids`` lists them.

    This is a point-in-time observation, not a lease: another orchestrator can
    act on the session at the same moment, and ``runner_state`` can lag a
    cross-replica disconnect by up to the runner heartbeat TTL.

    :param snap: ``GET /v1/sessions/{id}`` snapshot body.
    :param pending: The snapshot's ``pending_elicitations``.
    :param runner_online: The resolved runner connectivity.
    :returns: ``{"turn_state", "runner_state", "observed_at"}``.
    """
    if not _optional_string(snap.get("runner_id")):
        # An empty id can't be looked up, so it counts as unbound too.
        runner_state = "unbound"
    elif runner_online is True:
        runner_state = "connected"
    elif runner_online is False:
        runner_state = "disconnected"
    else:
        runner_state = "unknown"
    return {
        "turn_state": _session_turn_state(
            snap.get("status"),
            prompt_waiting=bool(pending),
            background_waiting=snap.get("waiting") is True,
        ),
        "runner_state": runner_state,
        "observed_at": int(time.time()),
    }


def _session_input_ids(value: object) -> tuple[list[str] | None, bool]:
    """Project receipt IDs without content; missing or malformed evidence stays unknown."""
    if not isinstance(value, list):
        return None, False
    identifiers: list[str] = []
    truncated = len(value) > MAX_PENDING_INPUTS
    for raw in value[:MAX_PENDING_INPUTS]:
        entry = _string_object_dict(raw)
        pending_id = entry.get("pending_id") if entry is not None else None
        if not isinstance(pending_id, str) or not 1 <= len(pending_id) <= 128:
            return None, truncated
        identifiers.append(pending_id)
    return identifiers, truncated


async def _session_get_info_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Return a session's metadata snapshot via ``GET /v1/sessions/{id}``.

    Resolves the target from ``args["session_id"]`` (falling back to the
    caller's own ``conversation_id`` when omitted), fetches the session
    snapshot, and projects the metadata fields — status, title, agent
    binding, runner binding, host and its reported harness readiness,
    reasoning effort, effective model, the server-resolved permission mode,
    parent linkage, workspace / git branch, project, persisted last-activity
    time, and the outstanding approval prompts (the prompts themselves plus a
    count). Runner connectivity comes from the snapshot's liveness, falling
    back to ``GET /v1/runners/{id}/status`` (``runner_online`` is ``None``
    when the lookup fails or no runner is bound); host readiness is
    best-effort via ``GET /v1/hosts/{id}``, and the project name via
    ``GET /v1/projects/{id}``. The full transcript is
    intentionally omitted — that is what ``sys_session_get_history`` returns.

    Maps a 404 to ``session_not_found`` and 401/403 to ``access_denied``
    (the server denied the read, so from the caller's vantage the target
    is one it may not see).

    With ``include_usage`` the snapshot also carries the spawn-tree usage
    aggregate, projected as ``usage``; it is opt-in because the aggregate
    reads every descendant session.

    ``lifecycle`` sums up the turn and runner state for orchestrators; see
    :func:`_session_lifecycle_projection`.

    :param args: Parsed tool arguments; optional ``session_id`` and
        ``include_usage``.
    :param conversation_id: The caller's own session id, used as the
        default target when ``session_id`` is omitted.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON metadata object, or a JSON error object.
    """
    raw_target = args.get("session_id") or conversation_id
    if not isinstance(raw_target, str) or not raw_target:
        return json.dumps(
            {"error": "sys_session_get_info requires a non-empty 'session_id' string"}
        )
    include_usage = args.get("include_usage") is True
    try:
        # ``status`` and ``runner_online`` are projected, so keep their lookups.
        resp = await _get_session_metadata(
            server_client,
            raw_target,
            timeout=30.0,
            headers={ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None,
            include_usage=include_usage,
            include_liveness=True,
            include_live_status=True,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_get_info failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "session_id": raw_target})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": raw_target})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_session_get_info returned {resp.status_code}"})
    snap: _JsonObject = resp.json()
    pending_value = snap.get("pending_elicitations")
    pending = pending_value if isinstance(pending_value, list) else []
    snap_agent_name = _optional_string(snap.get("agent_name"))
    snap_host_id = _optional_string(snap.get("host_id"))
    runner_online, configured_harnesses, project_name = await asyncio.gather(
        _session_runner_online(snap, server_client),
        _host_harnesses_or_none(snap_host_id, server_client),
        _project_name_or_none(_optional_string(snap.get("project_id")), server_client),
    )
    usage = {"usage": _session_usage_projection(snap)} if include_usage else {}
    pending_input_ids, pending_truncated = _session_input_ids(snap.get("pending_inputs"))
    failed_input_ids, failed_truncated = _session_input_ids(snap.get("failed_inputs"))
    return json.dumps(
        {
            "session_id": snap.get("id"),
            "status": snap.get("status"),
            # An archived session refuses messages from other sessions until unarchived.
            "archived": snap.get("archived"),
            # Persisted conversation activity is distinct from lifecycle
            # status: repeated polls with an unchanged value let an
            # orchestrator detect a running session that is not advancing.
            "last_activity_at": snap.get("updated_at"),
            "pending_input_ids": pending_input_ids,
            "pending_input_ids_truncated": pending_truncated,
            "failed_input_ids": failed_input_ids,
            "failed_input_ids_truncated": failed_truncated,
            "title": snap.get("title"),
            "agent_id": snap.get("agent_id"),
            # Present the public agent name: a native-UI wrapper session
            # (e.g. ``pi-native-ui``) reports its clean display name (``Pi``)
            # so the internal ``-native-ui`` wrapper name never leaks to the
            # model answering "what agent are you?". Non-wrapper names are
            # unchanged.
            "agent_name": public_agent_name(snap_agent_name),
            "runner_id": snap.get("runner_id"),
            "runner_online": runner_online,
            "host_id": snap.get("host_id"),
            "configured_harnesses": configured_harnesses,
            "parent_session_id": snap.get("parent_session_id"),
            "family": snap.get("family"),
            "created_by_session_id": (_string_mapping(snap.get("labels")) or {}).get(
                CREATED_BY_SESSION_LABEL_KEY
            ),
            "sub_agent_name": snap.get("sub_agent_name"),
            "reasoning_effort": snap.get("reasoning_effort"),
            # Effective model: a per-session override wins over the
            # agent spec's default; both may be None when unset.
            "model": snap.get("model_override") or snap.get("llm_model"),
            # Mode names are the ones sys_session_create's permission_mode takes;
            # None when the harness has none, the mode is unknown, or the server
            # predates the field.
            "permission_mode": _optional_string(snap.get("permission_mode")),
            "workspace": snap.get("workspace"),
            "git_branch": snap.get("git_branch"),
            "project_id": snap.get("project_id"),
            "project_name": project_name,
            # The outstanding approval prompts themselves (original
            # elicitation-request event dicts), plus a count for quick
            # status checks. Surfacing the prompts — not just a tally —
            # lets the orchestrator see what each blocked session is
            # waiting on.
            "pending_elicitations": pending,
            "pending_elicitation_count": len(pending),
            "lifecycle": _session_lifecycle_projection(snap, pending, runner_online),
            **usage,
        }
    )


def _omnigent_error_message(resp: httpx.Response) -> str | None:
    """
    Extract the human-readable message from an Omnigent error response.

    The server renders :class:`omnigent.errors.OmnigentError` as
    ``{"error": {"code": ..., "message": ...}}`` (see the exception
    handler in ``omnigent/server/app.py``). Return that ``message`` so a
    tool can surface the server's own explanation rather than a bare
    status code; return ``None`` when the body is not that envelope (a
    non-JSON body, or a differently-shaped payload) so the caller can
    fall back to a generic message.

    :param resp: The HTTP response whose body to parse, e.g. a 400 from
        ``PUT /v1/sessions/{id}/permissions``.
    :returns: The ``error.message`` string, or ``None`` if absent.
    """
    try:
        body = resp.json()
    except ValueError:
        # Non-JSON error body (e.g. an HTML proxy page) — no detail to surface.
        return None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = err.get("message")
            if isinstance(message, str) and message:
                return message
    return None


async def _session_share_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_spec: AgentSpec | None,
) -> str:
    """
    Grant a user access to a session via ``PUT /v1/sessions/{id}/permissions``.

    Resolves the target from ``args["session_id"]`` (falling back to the
    caller's own ``conversation_id`` when omitted), maps the friendly
    ``level`` name to the server's numeric level, and PUTs the grant.
    Same channel and security posture as the other session REST tools:
    the server enforces that ``server_client``'s identity holds
    manage-level access on the target (the session owner does), and caps
    public (``__public__``) grants at the configured ceiling (read by default).

    The spec's ``agent_session_sharing:`` policy is enforced HERE, in the
    runner, because the server cannot see it: an ``agent_session_sharing:
    none`` (or unknown) spec refuses every grant, and an
    ``agent_session_sharing: non-public`` spec refuses ``__public__``.
    This is the real gate — tool *advertisement* is gated in the
    ToolManager, but an unadvertised-yet-named call must still be denied
    so a prompt-injected agent can't escalate by emitting the tool name.

    Maps 404 to ``session_not_found`` and 401/403 to ``access_denied``;
    other 4xx/5xx surface the server's own error message when present
    (e.g. the "public is read-only" rejection of a ``__public__`` grant
    above read level) instead of a bare status code.

    :param args: Parsed tool arguments. Requires ``user_id`` (grantee
        email or ``"__public__"``); optional ``level`` (``"read"``
        default / ``"comment"`` / ``"edit"``; ``"manage"`` is a legacy alias) and ``session_id``.
    :param conversation_id: The caller's own session id, used as the
        default target when ``session_id`` is omitted.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The session's :class:`AgentSpec`; its
        ``agent_session_sharing`` policy gates this call. ``None`` (or
        ``agent_session_sharing: none``) fails closed — no grant is
        attempted.
    :returns: JSON ``{"shared": true, ...}`` on success, or a JSON
        error object.
    """
    target = args.get("session_id") or conversation_id
    if not isinstance(target, str) or not target:
        return json.dumps({"error": "sys_session_share requires a non-empty 'session_id' string"})
    user_id = args.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return json.dumps({"error": "sys_session_share requires a non-empty 'user_id'"})
    # Enforce the spec's ``agent_session_sharing:`` policy (SharePolicy is
    # a str-enum, so compare its value directly). ``none``/absent disables
    # the feature; ``__public__`` requires the ``public`` tier specifically.
    share_policy = getattr(agent_spec, "agent_session_sharing", None)
    if share_policy not in _SHARE_ENABLED_POLICIES:
        return json.dumps(
            {
                "error": (
                    "sys_session_share: session sharing is not enabled for this "
                    "agent (set agent_session_sharing: non-public or "
                    "agent_session_sharing: public in the spec)"
                ),
                "session_id": target,
            }
        )
    if user_id == _PUBLIC_USER_SENTINEL and share_policy != _SHARE_PUBLIC_POLICY:
        return json.dumps(
            {
                "error": (
                    "sys_session_share: public ('__public__') sharing is not "
                    "enabled for this agent (requires agent_session_sharing: "
                    "public); grant a specific user instead"
                ),
                "session_id": target,
            }
        )
    # Friendly level name -> the server's numeric permission level
    # (see GrantPermissionRequest; comment is 5, not between read and edit).
    # "manage" is no longer advertised but still accepted from older callers.
    level_by_name = {"read": 1, "edit": 2, "comment": 5, "manage": 3}
    advertised_levels = ("read", "comment", "edit")
    level_name = args.get("level", "read")
    if level_name not in level_by_name:
        return json.dumps(
            {"error": f"sys_session_share: level must be one of {sorted(advertised_levels)}"}
        )
    try:
        resp = await server_client.put(
            f"{_session_url(target)}/permissions",
            json={"user_id": user_id, "level": level_by_name[level_name]},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_share failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "session_id": target})
    if resp.status_code in (401, 403):
        denied: dict[str, str] = {"error": "access_denied", "session_id": target}
        # A 403 isn't always about ownership — e.g. the server refuses comment
        # grants while comment sharing is off — so pass its reason along.
        detail = _omnigent_error_message(resp)
        if detail is not None:
            denied["detail"] = detail
        return json.dumps(denied)
    if resp.status_code >= 400:
        # Surface the server's own message when present — e.g. the 400
        # rejecting a __public__ grant above read level carries "Public
        # access is limited to read-only (level 1)", which is far more
        # actionable for the agent than a bare status code.
        detail = _omnigent_error_message(resp)
        if detail is not None:
            return json.dumps(
                {"error": detail, "status_code": resp.status_code, "session_id": target}
            )
        return json.dumps({"error": f"sys_session_share returned {resp.status_code}"})
    return json.dumps(
        {"shared": True, "session_id": target, "user_id": user_id, "level": level_name}
    )


async def _execute_agent_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
) -> str:
    """
    Runner-local handler for ``sys_agent_get`` / ``sys_agent_download``.

    The runner has no in-process ``AgentStore`` / ``ArtifactStore``, so
    these proxy the Omnigent server's REST endpoints over ``server_client``:

    - ``sys_agent_get`` → ``GET /v1/sessions/{id}/agent`` (project the
      :class:`~omnigent.server.schemas.AgentObject`)
    - ``sys_agent_download`` → ``GET /v1/sessions/{id}/agent/contents``,
      write the ``.tar.gz`` into the agent's local os_env cwd, return the
      path
    - ``sys_agent_list`` → ``GET /v1/agents`` + ``GET /v1/sessions`` +
      local-config scan (no ``session_id``)

    :param tool_name: ``"sys_agent_get"``, ``"sys_agent_download"``, or
        ``"sys_agent_list"``.
    :param args: Parsed tool arguments; ``session_id`` required for
        get/download, ignored for list.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param agent_spec: The running agent's spec — used (with
        ``conversation_id`` / ``runner_workspace``) to resolve the
        os_env cwd that ``sys_agent_download`` writes into and
        ``sys_agent_list`` scans for local configs.
    :param conversation_id: The caller's session id, for os_env cwd
        resolution, e.g. ``"conv_abc123"``.
    :param runner_workspace: The runner's workspace dir, authoritative
        for the os_env cwd when present.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if tool_name == "sys_agent_list":
        window = _discovery_list_window(
            args,
            tool_name,
            ("builtins", "session_agents", "local_configs"),
            {},
        )
        if isinstance(window, str):
            return window
        limit, cursor_state, continued = window
        return await _agent_list_via_rest(
            server_client,
            agent_spec=agent_spec,
            conversation_id=conversation_id,
            runner_workspace=runner_workspace,
            limit=limit,
            cursor_state=cursor_state,
            continued=continued,
        )
    session_id = args.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return json.dumps({"error": f"{tool_name} requires a non-empty 'session_id' string"})
    if tool_name == "sys_agent_get":
        return await _agent_get_via_rest(session_id, server_client)
    return await _agent_download_via_rest(
        session_id,
        args,
        server_client,
        agent_spec=agent_spec,
        conversation_id=conversation_id,
        runner_workspace=runner_workspace,
    )


async def _agent_get_via_rest(
    session_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Return a session's bound-agent metadata via ``GET .../agent``.

    Projects the :class:`~omnigent.server.schemas.AgentObject` fields
    the orchestrator cares about: agent id, name, version, description,
    harness, MCP server summaries, and guardrail policy summaries. Maps a
    404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param session_id: The session whose bound agent to inspect, e.g.
        ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON agent-metadata object, or a JSON error object.
    """
    try:
        resp = await server_client.get(f"{_session_url(session_id)}/agent", timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_agent_get failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "session_id": session_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": session_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_agent_get returned {resp.status_code}"})
    agent: _JsonObject = resp.json()
    return json.dumps(
        {
            "session_id": session_id,
            "agent_id": agent.get("id"),
            "name": agent.get("name"),
            "version": agent.get("version"),
            "description": agent.get("description"),
            "harness": agent.get("harness"),
            "mcp_servers": agent.get("mcp_servers") or [],
            "policies": agent.get("policies") or [],
        }
    )


def _agent_bundle_filename(
    dest_filename: object,
    agent_name: str,
    agent_version: str,
) -> str | None:
    """
    Resolve the local filename for a downloaded agent bundle.

    Uses the caller's ``dest_filename`` when given, else defaults to
    ``"<agent_name>-v<version>.tar.gz"``. The result must be a bare
    filename — any path separator (a traversal attempt) is rejected by
    returning ``None`` so the caller surfaces an error rather than
    writing outside the working directory.

    :param dest_filename: Caller-supplied filename, or ``None`` to use
        the default. Anything non-str is treated as absent.
    :param agent_name: Agent name from the ``X-Agent-Name`` header, e.g.
        ``"researcher"``.
    :param agent_version: Agent version from the ``X-Agent-Version``
        header, e.g. ``"3"``.
    :returns: A safe bare filename, or ``None`` for an invalid caller or header value.
    """
    safe_name = (
        "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in agent_name) or "agent"
    )
    filename = (
        dest_filename
        if isinstance(dest_filename, str) and dest_filename
        else f"{safe_name}-v{agent_version}.tar.gz"
    )
    if "/" in filename or "\\" in filename or "\x00" in filename or filename in (".", ".."):
        return None
    return filename


def _write_agent_bundle(directory: Path, filename: str, content: bytes) -> None:
    """Write a validated bare filename without following a destination symlink."""
    from omnigent.inner.os_env import _DIR_TRAVERSE_FLAGS

    directory_fd = os.open(directory, _DIR_TRAVERSE_FLAGS | os.O_NOFOLLOW)
    try:
        file_fd = os.open(
            filename,
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o666,
            dir_fd=directory_fd,
        )
        with os.fdopen(file_fd, "wb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("Agent bundle destination is not a regular file")
            file.truncate(0)
            file.write(content)
    finally:
        os.close(directory_fd)


async def _agent_download_via_rest(
    session_id: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
) -> str:
    """
    Download a session's agent bundle and write it to the agent's disk.

    Fetches the ``.tar.gz`` from ``GET /v1/sessions/{id}/agent/contents``
    and writes the bytes into the agent's os_env working directory — the
    same cwd the agent's ``sys_os_*`` tools operate on (resolved via
    :func:`_effective_runner_os_env_spec`, so a ``caller_process``
    os_env's cwd is the ``runner_workspace`` or the per-conversation
    tmpdir). The default filename is ``"<agent_name>-v<version>.tar.gz"``
    (from the ``X-Agent-*`` response headers); a caller-supplied
    ``dest_filename`` overrides it. Returns the written path so the
    orchestrator can extract (``sys_os_shell``) and read
    (``sys_os_read``) the bundle.

    NOTE: writing through the resolved cwd is correct for the default
    ``caller_process`` os_env (a real local directory). A non-local
    sandbox whose filesystem differs from the runner's would not see the
    file; such os_env types are out of scope for v1 agent download.

    Maps a 404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param session_id: The session whose agent bundle to download.
    :param args: Parsed tool arguments; optional ``dest_filename``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The running agent's spec, for os_env resolution.
    :param conversation_id: The caller's session id, for os_env cwd.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: JSON ``{path, agent_name, agent_version, bytes_written, redacted}``,
        or a JSON error object.
    """
    try:
        resp = await server_client.get(
            f"{_session_url(session_id)}/agent/contents",
            timeout=60.0,
            # The server redacts unless the turn's actor may read the bundle verbatim.
            headers={AGENT_DOWNLOAD_TOOL_HEADER: conversation_id or ""},
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_agent_download failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "session_id": session_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": session_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_agent_download returned {resp.status_code}"})
    agent_name = resp.headers.get("X-Agent-Name", "agent")
    agent_version = resp.headers.get("X-Agent-Version", "0")
    filename = _agent_bundle_filename(args.get("dest_filename"), agent_name, agent_version)
    if filename is None:
        return json.dumps(
            {"error": "sys_agent_download dest_filename must be a bare filename, not a path"}
        )
    spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert spec.cwd is not None
    cwd = Path(spec.cwd)
    await asyncio.to_thread(cwd.mkdir, parents=True, exist_ok=True)
    # Retain the containment check for the path-based platform fallback.
    resolved_cwd = cwd.resolve()
    dest = (resolved_cwd / filename).resolve()
    if not dest.is_relative_to(resolved_cwd):
        return json.dumps(
            {"error": "sys_agent_download resolved destination escapes the working directory"}
        )
    try:
        if _OPEN_BENEATH_SUPPORTED:
            await asyncio.to_thread(_write_agent_bundle, resolved_cwd, filename, resp.content)
        else:
            await asyncio.to_thread(dest.write_bytes, resp.content)
    except (OSError, ValueError) as exc:
        return json.dumps({"error": f"sys_agent_download failed: {exc}"})
    return json.dumps(
        {
            "path": str(dest),
            "agent_name": agent_name,
            "agent_version": agent_version,
            "bytes_written": len(resp.content),
            "redacted": resp.headers.get("X-Agent-Bundle-Redacted") == "true",
        }
    )


async def _agent_list_fetch(
    path: str,
    server_client: httpx.AsyncClient,
    *,
    after: str | None,
    limit: int,
    exhausted: bool = False,
) -> _DiscoveryPage:
    """
    Fetch one cursor page of a paginated list endpoint.

    Best-effort: returns ``[]`` on transport error or non-200 so a single
    failing source degrades ``sys_agent_list`` to "that section is empty"
    rather than failing the whole call.

    :param path: The list endpoint path, e.g. ``"/v1/agents"`` or
        ``"/v1/sessions"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param after: Server cursor from the previous page, if any.
    :param limit: Maximum number of source rows to fetch.
    :param exhausted: Skip a source whose cursor has reached its end.
    :returns: Rows and server continuation metadata.
    """
    if exhausted:
        return _DiscoveryPage([], False)
    try:
        params: dict[str, str | int] = {"limit": limit, "order": "desc"}
        if path == "/v1/sessions":
            params["visibility"] = "all"
        if after is not None:
            params["after"] = after
        resp = await server_client.get(path, params=params, timeout=30.0)
    except Exception:  # noqa: BLE001
        return _DiscoveryPage([], False, failed=True)
    return _discovery_response_page(resp, sent_cursor=after)


def _scan_local_agent_configs(configs_dir: Path) -> list[_JsonObject]:
    """
    Scan a directory for locally-authored agent config YAMLs.

    Reads each ``*.yaml`` under ``configs_dir`` (the agent-config subdir
    of the os_env cwd), extracting ``name`` and ``description`` for the
    listing. Files that don't parse to a mapping are skipped (defensive —
    a stray non-config YAML shouldn't break the scan). Returns ``[]``
    when the directory is missing or cannot be scanned safely.

    :param configs_dir: The agent-config directory to scan, e.g.
        ``<cwd>/.omnigent/agent-configs``.
    :returns: ``[{"name", "path", "description"}, ...]``, sorted by path.
    """
    import yaml

    if not _BUNDLE_WALK_BENEATH_SUPPORTED:
        return []
    entries: list[_JsonObject] = []
    try:
        # Both writable components (.omnigent and agent-configs) must refuse links.
        parent_fd = os.open(configs_dir.parent, _BUNDLE_DIR_OPEN_FLAGS)
        try:
            configs_fd = os.open(configs_dir.name, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    except OSError:
        return []
    try:
        for name in sorted(os.listdir(configs_fd)):
            if not name.endswith(".yaml"):
                continue
            try:
                with _open_bundle_file(name, configs_fd) as (handle, _):
                    loaded = yaml.safe_load(handle.read().decode("utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(loaded, dict):
                continue
            entries.append(
                {
                    "name": loaded.get("name"),
                    "path": str(configs_dir / name),
                    "description": loaded.get("description"),
                }
            )
    except OSError:
        return []
    finally:
        os.close(configs_fd)
    return entries


#: Budget for the confinement lookup. Short on purpose: a slow or wedged
#: server must not hold an agent listing open, and an unanswered lookup
#: fails open to the unfiltered list.
_SPAWN_FAMILY_TIMEOUT_S = 5.0

#: Resolved confinement per session. Routing state is stamped at create and
#: never changes, so one lookup serves every later ``sys_agent_list``. Only
#: sessions with routing armed locally reach it, and only answered lookups
#: are stored, so a fail-open miss is retried next call.
_spawn_family_cache: dict[str, str | None] = {}


async def _spawn_family(
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
) -> str | None:
    """Return the model family a session's spawns are confined to.

    Only a session running Smart Routing on a PINNED harness confines
    them: its spawns are routed inside its own family, so an agent from
    another family has no candidate model it could be routed onto and
    must never be offered as spawnable in the first place. An
    auto-harness session hands the family choice to the router, and a
    plain session is not routed at all — both see the whole surface, byte
    for byte as before.

    The runner-local routing class answers for those two cases without
    touching the server, so a plain session — the overwhelming majority —
    pays nothing for a feature it does not use. Only a locally pinned
    routed session spends the one cached lookup that reads the
    subagent-routing switch.

    Best-effort: an unreadable or slow session read fails open to "no
    confinement", because a discovery listing must not block on the
    routing lookup. The child-create gate is the enforcement.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session's id, or ``None``.
    :returns: ``"claude"`` / ``"gpt"`` / ``"pi"`` when the caller's spawns
        are confined to that family, else ``None``.
    """
    from types import SimpleNamespace

    from omnigent.runner.subagent_routing import (
        auto_harness_session,
        harness_family,
        session_routing_class,
        subagent_routing_enabled,
    )

    if conversation_id is None:
        return None
    local = session_routing_class(conversation_id)
    if not local.routing_enabled or local.auto_harness:
        return None
    if conversation_id in _spawn_family_cache:
        return _spawn_family_cache[conversation_id]
    try:
        resp = await _get_session_metadata(
            server_client, conversation_id, timeout=_SPAWN_FAMILY_TIMEOUT_S
        )
    except Exception:  # noqa: BLE001 — discovery must not fail on this read
        return None
    if resp.status_code != 200:
        return None
    snapshot = _string_object_dict(resp.json())
    if snapshot is None:
        return None
    family: str | None = None
    if subagent_routing_enabled(_optional_string(snapshot.get("subagent_routing_override"))):
        harness = _optional_string(snapshot.get("harness"))
        labels = _string_object_dict(snapshot.get("labels")) or {}
        # The shared predicate reads the same two fields off a conversation row.
        row = SimpleNamespace(
            labels={key: value for key, value in labels.items() if isinstance(value, str)},
            harness_override=harness,
        )
        if not auto_harness_session(row):
            family = harness_family(harness)
    _spawn_family_cache[conversation_id] = family
    return family


def forget_spawn_family(conversation_id: str) -> None:
    """Drop the cached spawn confinement for a finished session.

    :param conversation_id: Session/conversation identifier.
    """
    _spawn_family_cache.pop(conversation_id, None)


def _in_spawn_family(builtins: list[_JsonObject], family: str | None) -> list[_JsonObject]:
    """Drop built-in agents *family* cannot serve.

    :param builtins: Projected ``builtins`` rows, each carrying ``harness``.
    :param family: The caller's confined family, or ``None`` to keep all.
    :returns: The rows a session confined to *family* may spawn. An agent
        whose harness has no family (unknown, or multi-family like pi) is
        kept: nothing proves it is out of family.
    """
    if family is None:
        return builtins
    from omnigent.runner.subagent_routing import harness_family

    kept: list[_JsonObject] = []
    for row in builtins:
        harness = row.get("harness")
        row_family = harness_family(harness) if isinstance(harness, str) else None
        if row_family is None or row_family == family:
            kept.append(row)
    return kept


_AGENT_READINESS_TIMEOUT_S = 5.0
_AGENT_READINESS_MAX_DEPTH = 16


async def _agent_list_host_readiness(
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
) -> _JsonObject | None:
    """Use the runner's host identity, with a bounded legacy session fallback."""
    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

    try:
        async with asyncio.timeout(_AGENT_READINESS_TIMEOUT_S):
            host_id = os.environ.get(RUNNER_SLICE_KEY_ENV_VAR)
            if host_id:
                return await _host_harnesses_or_none(host_id, server_client)
            seen: set[str] = set()
            while conversation_id and conversation_id not in seen:
                if len(seen) >= _AGENT_READINESS_MAX_DEPTH:
                    return None
                seen.add(conversation_id)
                response = await _get_session_metadata(
                    server_client, conversation_id, timeout=_AGENT_READINESS_TIMEOUT_S
                )
                if response.status_code != 200:
                    return None
                snapshot = _string_object_dict(response.json())
                if snapshot is None:
                    return None
                host_id = _optional_string(snapshot.get("host_id"))
                if host_id:
                    return await _host_harnesses_or_none(host_id, server_client)
                conversation_id = _optional_string(snapshot.get("parent_session_id"))
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
    return None


async def _agent_list_via_rest(
    server_client: httpx.AsyncClient,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
) -> str:
    """
    List agents across built-ins, session-bound, and local, with host readiness.

    Fans out three independent reads — each degrades to an empty section
    on failure rather than failing the whole call:

    - ``builtins``: ``GET /v1/agents`` (template agents), projected to
      ``{agent_id, name, description, harness}``.
    - ``session_agents``: ``GET /v1/sessions``, projected to
      ``{session_id, agent_id, agent_name, status}`` so the caller can
      launch the agent directly (``sys_session_create`` by
      ``agent_id``) or ``sys_agent_get`` / ``sys_agent_download`` a
      chosen session.
    - ``local_configs``: a scan of the os_env cwd's agent-config subdir
      (YAMLs authored with ``sys_os_write`` per the agent-authoring
      skill), projected to ``{name, path, description}``.

    On a pinned Smart Routing session the ``builtins`` section is confined
    to the caller's own model family (:func:`_spawn_family`) — an agent it
    could never route a spawn onto is not a launchable agent for it. The
    other two sections carry no harness to filter on; the child-create gate
    refuses those.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The running agent's spec, for os_env cwd
        resolution of the local-config scan.
    :param conversation_id: The caller's session id, for os_env cwd.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :param limit: Optional maximum rows returned from each source. When
        omitted, the complete legacy result is preserved while it fits.
    :param cursor_state: Opaque continuation positions for each source.
    :returns: The legacy complete JSON result while it fits, otherwise a
        bounded page with continuation metadata.
    """
    default_source_limit = limit or _AGENT_LIST_PAGE_LIMIT

    spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert spec.cwd is not None
    configs_dir = Path(spec.cwd) / _AGENT_CONFIG_SUBDIR
    # Started now so the first server fetch runs alongside these reads.
    side_reads = asyncio.gather(
        asyncio.to_thread(_scan_local_agent_configs, configs_dir),
        _agent_list_host_readiness(server_client, conversation_id),
        _spawn_family(server_client, conversation_id),
    )
    from omnigent.harness_availability import harness_launch_availability

    async def _fetch(
        source_limit: int | None,
    ) -> tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]:
        server_limit = source_limit or default_source_limit
        builtins_page, sessions_page = await asyncio.gather(
            _agent_list_fetch(
                "/v1/agents",
                server_client,
                after=cursor_state["builtins"][1],
                limit=server_limit,
                exhausted=cursor_state["builtins"][0] == _DISCOVERY_END,
            ),
            _agent_list_fetch(
                "/v1/sessions",
                server_client,
                after=cursor_state["session_agents"][1],
                limit=server_limit,
                exhausted=cursor_state["session_agents"][0] == _DISCOVERY_END,
            ),
        )
        local_configs, readiness, family = await side_reads
        local_state, local_after = cursor_state["local_configs"]
        if local_state == _DISCOVERY_END:
            remaining_configs = []
        elif local_after is not None:
            remaining_configs = [
                row for row in local_configs if str(row.get("path", "")) > local_after
            ]
        else:
            remaining_configs = local_configs
        listing = _project_agent_list(
            builtins_page.rows,
            sessions_page.rows,
            remaining_configs[:default_source_limit],
        )
        listing["builtins"] = _in_spawn_family(listing["builtins"], family)
        for row in listing["builtins"]:
            available, reason = harness_launch_availability(
                _optional_string(row.get("harness")), readiness
            )
            row["available_on_host"] = available
            row["unavailable_reason"] = reason
        return listing, {
            "builtins": builtins_page,
            "session_agents": sessions_page,
            "local_configs": _DiscoveryPage(
                listing["local_configs"],
                len(listing["local_configs"]) < len(remaining_configs),
                row_cursors=True,
            ),
        }

    return await _fitted_discovery_result(
        _fetch,
        limit=limit,
        cursor_state=cursor_state,
        continued=continued,
        tool_name="sys_agent_list",
        filters={},
    )


def _project_agent_list(
    builtins_raw: list[_JsonObject],
    sessions_raw: list[_JsonObject],
    local_configs: list[_JsonObject],
) -> dict[str, list[_JsonObject]]:
    """
    Project the three raw ``sys_agent_list`` sources into the tool result.

    Built-in :class:`AgentObject` rows are projected to
    ``{agent_id, name, description, harness}`` (note ``id`` → ``agent_id``
    for naming consistency with the rest of the surface); session rows to
    ``{session_id, agent_id, agent_name, status}``; local configs pass
    through unchanged.

    :param builtins_raw: ``data`` rows from ``GET /v1/agents``.
    :param sessions_raw: ``data`` rows from ``GET /v1/sessions``.
    :param local_configs: Entries from :func:`_scan_local_agent_configs`.
    :returns: ``{builtins, session_agents, local_configs}``.
    """
    builtins: list[_JsonObject] = [
        {
            "agent_id": a.get("id"),
            "name": a.get("name"),
            "description": a.get("description"),
            "harness": a.get("harness"),
        }
        for a in builtins_raw
    ]
    session_agents: list[_JsonObject] = [
        {
            "session_id": s.get("id"),
            "agent_id": s.get("agent_id"),
            "agent_name": s.get("agent_name"),
            "status": s.get("status"),
        }
        for s in sessions_raw
    ]
    return {
        "builtins": builtins,
        "session_agents": session_agents,
        "local_configs": local_configs,
    }


def _session_list_filters(
    agent_name: object,
    include_archived: bool,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    project: str | None = None,
    created_by_this_session: bool = False,
    needs_user: bool = False,
) -> _JsonObject:
    """
    The ``sys_session_list`` filters a continuation cursor is bound to.

    ``include_archived`` and a non-default ``visibility`` are recorded only
    when set, so cursors issued before those arguments existed still match a
    call that omits them.

    :param agent_name: The caller's ``agent_name`` argument, e.g. ``"researcher"``.
    :param include_archived: Whether archived sessions are listed.
    :param visibility: Which sessions the global view covers, e.g. ``"mine"``.
    :param created_by_this_session: Whether only the caller's workers are listed.
    :param needs_user: Whether only sessions that need the user are listed.
    :returns: The filter mapping, e.g. ``{"agent_name": None}``.
    """
    filters: _JsonObject = {
        "agent_name": agent_name if isinstance(agent_name, str) and agent_name else None
    }
    if include_archived:
        filters["include_archived"] = True
    if visibility != _SESSION_LIST_DEFAULT_VISIBILITY:
        filters["visibility"] = visibility
    if project is not None:
        filters["project"] = project
    if created_by_this_session:
        filters["created_by_this_session"] = True
    if needs_user:
        filters["needs_user"] = True
    return filters


def _row_needs_user(row: _JsonObject, failed_since: float) -> bool:
    """Whether a listed session waits on the user, or failed after *failed_since*."""
    if row["turn_state"] == "waiting_on_input":
        return True
    last_activity = row.get("last_activity_at")
    return row["turn_state"] == "failed" and (
        not isinstance(last_activity, (int, float)) or last_activity >= failed_since
    )


async def _session_list_via_rest(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_name: object = None,
    *,
    include_archived: bool = False,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    project: str | None = None,
    created_by_this_session: bool = False,
    needs_user: bool = False,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
) -> str:
    """
    Return the two-view session list: ``sub_agents`` + global ``sessions``.

    ``sub_agents`` is the caller's named-sub-agent view (children, plus
    parent/siblings when the caller is itself a child) — see
    :func:`_collect_sub_agents`. ``sessions`` is the **global**,
    permission-bounded list of the caller's own sessions (or, per
    ``visibility``, those shared with them or both), each
    annotated with status + runner connectivity, optionally filtered by
    ``agent_name`` — see :func:`_collect_global_sessions`. Both are
    best-effort: a failure in either view yields an empty list for it
    rather than failing the whole call.

    :param conversation_id: The caller session id, e.g. ``"conv_root1"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter for the global
        ``sessions`` view; ignored for ``sub_agents``.
    :param include_archived: Also list archived sessions in the global view.
    :param visibility: ``"mine"``, ``"shared"`` or ``"all"`` — the server's
        ownership filter for the global view.
    :param created_by_this_session: List only sessions the caller started, and
        skip the ``sub_agents`` view.
    :param needs_user: List only sessions that need the user, with what each waiting
        one asks, and skip the ``sub_agents`` view.
    :param limit: Optional maximum rows returned from the global sessions view;
        :data:`_SESSION_LIST_DEFAULT_LIMIT` when omitted.
    :param cursor_state: Opaque continuation position for the global sessions view.
    :returns: The complete JSON result when no ``limit`` was given and at most
        :data:`_SESSION_LIST_DEFAULT_LIMIT` sessions exist, otherwise a bounded
        page with continuation metadata.
    """
    # A filtered listing doesn't need this session's named children.
    filtered = created_by_this_session or needs_user
    sub_agents = [] if filtered else await _collect_sub_agents(conversation_id, server_client)
    failed_since = time.time() - _NEEDS_USER_FAILURE_MAX_AGE_S
    scope_locally = (
        cursor_state["sessions"][0] != _DISCOVERY_END
        and include_archived
        and visibility != "all"
        and not await _server_scopes_archives(server_client)
    )
    viewer_id: str | None = None
    viewer_resolved = True
    if scope_locally:
        viewer_resolved, viewer_id = await _session_list_viewer(server_client)

    def _keep(row: _JsonObject) -> bool:
        if created_by_this_session and row.get("created_by_session_id") != conversation_id:
            return False
        return not needs_user or _row_needs_user(row, failed_since)

    async def _fetch(
        source_limit: int | None,
    ) -> tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]:
        page_limit = source_limit or limit or _SESSION_LIST_DEFAULT_LIMIT
        if cursor_state["sessions"][0] == _DISCOVERY_END:
            sessions_page = _DiscoveryPage([], False)
        elif not viewer_resolved:
            sessions_page = _DiscoveryPage([], False, failed=True)
        elif filtered:
            sessions_page = await _collect_filtered_sessions(
                conversation_id,
                server_client,
                agent_name,
                keep=_keep,
                include_archived=include_archived,
                visibility=visibility,
                scope_locally=scope_locally,
                viewer_id=viewer_id,
                project=project,
                after=cursor_state["sessions"][1],
                limit=page_limit,
            )
            if needs_user:
                await _fill_waiting_for(sessions_page.rows[:page_limit], server_client)
        else:
            sessions_page = await _collect_global_sessions(
                server_client,
                agent_name,
                conversation_id=conversation_id,
                include_archived=include_archived,
                visibility=visibility,
                scope_locally=scope_locally,
                viewer_id=viewer_id,
                project=project,
                after=cursor_state["sessions"][1],
                limit=page_limit,
            )
        sections = {
            "sub_agents": cast(list[_JsonObject], sub_agents),
            "sessions": sessions_page.rows,
        }
        return sections, {"sessions": sessions_page}

    result = await _fitted_discovery_result(
        _fetch,
        limit=limit,
        cursor_state=cursor_state,
        continued=continued,
        tool_name="sys_session_list",
        filters=_session_list_filters(
            agent_name,
            include_archived,
            visibility,
            project,
            created_by_this_session,
            needs_user,
        ),
        page_sections=("sessions",),
        default_limit=_SESSION_LIST_DEFAULT_LIMIT,
    )
    return await _fill_returned_runner_online(result, server_client)


async def _fill_waiting_for(rows: list[_JsonObject], server_client: httpx.AsyncClient) -> None:
    """
    Add ``waiting_for``, what the session asks, to the first waiting rows.

    The list is empty when the prompt was answered meanwhile or can't be read, so
    one unreadable session never hides the others.

    :param rows: Listed sessions, changed in place.
    :param server_client: HTTP client pointed at the Omnigent server.
    """
    from omnigent.runtime import pending_elicitations

    slots = asyncio.Semaphore(_RUNNER_STATUS_CONCURRENCY)

    async def _fill(row: _JsonObject) -> None:
        async with slots:
            meta = await _fetch_peek_meta(str(row["session_id"]), server_client)
        row["waiting_for"] = [
            {
                key: value[:_NEEDS_USER_PROMPT_MAX_CHARS] if isinstance(value, str) else value
                for key, value in pending_elicitations.project_for_peek(event).items()
                if key in _NEEDS_USER_PROMPT_KEYS
            }
            for event in meta.pending_elicitations[:_NEEDS_USER_PROMPTS_PER_SESSION]
        ]

    waiting = [
        row for row in rows if row["turn_state"] == "waiting_on_input" and "blocked_on" not in row
    ]
    await asyncio.gather(*(_fill(row) for row in waiting[:_NEEDS_USER_PROMPT_READS]))


async def _collect_filtered_sessions(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_name: object,
    *,
    keep: Callable[[_JsonObject], bool],
    include_archived: bool,
    visibility: str,
    scope_locally: bool,
    viewer_id: str | None,
    project: str | None,
    after: str | None,
    limit: int,
) -> _DiscoveryPage:
    """
    The global session view narrowed to the rows *keep* accepts.

    Pages ``GET /v1/sessions`` in large source pages here, so an agent makes one
    call instead of following a cursor through every session it owns. Stops after
    more than ``limit`` matches, at the end of the listing, or once
    :data:`_FILTERED_SESSIONS_SCAN_LIMIT` rows were scanned.

    :param conversation_id: The caller, e.g. ``"conv_manager"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter, as for the global view.
    :param keep: Whether a projected row belongs in the result.
    :param include_archived: Also list archived sessions.
    :param visibility: The server's ownership filter, e.g. ``"mine"``.
    :param scope_locally: Apply the legacy archive ownership filter with *viewer_id*.
    :param viewer_id: Resolved caller identity; ``None`` on an unauthenticated server.
    :param project: Optional project-name filter.
    :param after: Position from a previous call (:func:`_created_scan_position`), if any.
    :param limit: Rows the caller asked for; one extra match proves more remain.
    :returns: The matching rows and the source continuation state.
    """
    server_after: str | None = None
    skip_through: str | None = None
    if after is not None:
        # A cursor minted before positions were structured holds a plain server
        # cursor. Failing on it would return the same cursor forever.
        server_after, skip_through = _parse_created_scan_position(after) or (after, None)
    position = after
    matches: list[_JsonObject] = []
    positions: list[str] = []
    scanned = 0
    while True:
        page = await _collect_global_sessions(
            server_client,
            agent_name,
            conversation_id=conversation_id,
            include_archived=include_archived,
            visibility=visibility,
            scope_locally=scope_locally,
            viewer_id=viewer_id,
            project=project,
            after=server_after,
            limit=_AGENT_LIST_PAGE_LIMIT,
        )
        if page.cursor_expired:
            return page
        if page.failed:
            # A failed read can't prove a match is absent, so never report "none".
            return _DiscoveryPage(
                matches,
                True,
                position,
                failed=not matches,
                row_cursors=True,
                row_positions=tuple(positions),
            )
        rows = page.rows
        if skip_through is not None:
            # Rows up to the last one returned were already seen. If it has since
            # disappeared, the whole page is kept: a repeat beats a silent skip.
            seen = [row.get("session_id") for row in rows]
            if skip_through in seen:
                rows = rows[seen.index(skip_through) + 1 :]
            skip_through = None
        for row in rows:
            if keep(row):
                matches.append(row)
                positions.append(_created_scan_position(server_after, str(row["session_id"])))
        scanned += _AGENT_LIST_PAGE_LIMIT
        next_position = (
            _created_scan_position(page.next_after, None) if page.next_after is not None else None
        )
        if (
            not page.has_more
            or next_position is None
            or len(matches) > limit
            or scanned >= _FILTERED_SESSIONS_SCAN_LIMIT
        ):
            return _DiscoveryPage(
                matches,
                page.has_more,
                next_position,
                row_cursors=True,
                row_positions=tuple(positions),
            )
        server_after = page.next_after
        position = next_position


def _created_scan_position(server_after: str | None, skip_through: str | None) -> str:
    """
    Encode where a filtered scan resumes.

    Only cursors the server issued are ever sent as ``after``, since a server
    may issue opaque page tokens that reject a session id. Resuming inside a
    source page re-reads it from *server_after* and skips through *skip_through*.

    :param server_after: Cursor that fetches the source page, ``None`` for the first.
    :param skip_through: Last row already returned from that page, if any.
    :returns: The position string stored in the continuation cursor.
    """
    return json.dumps({"after": server_after, "skip": skip_through}, separators=(",", ":"))


def _parse_created_scan_position(position: str) -> tuple[str | None, str | None] | None:
    """Decode :func:`_created_scan_position`; ``None`` when *position* isn't one."""
    try:
        decoded = json.loads(position)
    except ValueError:
        return None
    if not isinstance(decoded, dict) or set(decoded) != {"after", "skip"}:
        return None
    server_after, skip_through = decoded["after"], decoded["skip"]
    if not all(v is None or (isinstance(v, str) and v) for v in (server_after, skip_through)):
        return None
    return server_after, skip_through


async def _fill_returned_runner_online(result: str, server_client: httpx.AsyncClient) -> str:
    """
    Resolve ``runner_online`` for the session rows the tool actually returns.

    The global view can fetch more sessions than the output budget keeps
    (an older server's archive fallback fetches :data:`_AGENT_LIST_PAGE_LIMIT`),
    so resolving before paging fired one status call per runner across the
    whole fetch. Rows are sized with the :data:`_RUNNER_ONLINE_SIZING_PLACEHOLDER`,
    the widest value, so the chosen page stays within the budget once real
    values replace it.

    :param result: Serialized ``sys_session_list`` result from
        :func:`_bounded_discovery_result`.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The same result with each returned row's ``runner_online``
        resolved; error results pass through unchanged.
    """
    payload = json.loads(result)
    rows = payload.get("sessions")
    if not isinstance(rows, list) or not rows:
        return result
    online = await _resolve_runner_online_map(rows, server_client)
    for row in rows:
        row["runner_online"] = online.get(_optional_string(row.get("runner_id")) or "")
    return json.dumps(payload)


async def _open_file_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Validate and forward a UI request using only the calling session's identity."""
    if server_client is None or not conversation_id:
        return json.dumps({"error": "ui_open_file requires server access and a session id"})
    try:
        body = OpenFileRequest.model_validate(args)
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/ui/open-file",
            json=body.model_dump(),
            timeout=30.0,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or type(result.get("subscribers")) is not int:
            return json.dumps({"error": "ui_open_file returned an invalid delivery response"})
        return json.dumps(result)
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"ui_open_file failed: {exc}"})


async def _rename_current_session_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Rename the calling session through the server API.

    Session naming is metadata, never a prerequisite for the user's turn.
    Every failure therefore becomes a tool-result envelope so a missing route,
    unavailable server, or malformed response cannot abort the harness session.
    """
    if server_client is None:
        return json.dumps({"error": "sys_session_rename requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "sys_session_rename requires a session id"})
    title = args.get("title")
    if not isinstance(title, str):
        return json.dumps({"error": "sys_session_rename requires a string 'title'"})
    # Enforce exactly the bounds the tool schema advertises to the LLM.
    max_chars = _SESSION_RENAME_TITLE_MAX_CHARS
    if len(title) < 2 or len(title) > max_chars:
        return json.dumps({"error": f"sys_session_rename title must be 2-{max_chars} characters"})
    if "\n" in title or "\r" in title:
        return json.dumps({"error": "sys_session_rename title must be a single line"})
    normalized_title = " ".join(title.split())
    if len(normalized_title) < 2:
        return json.dumps({"error": f"sys_session_rename title must be 2-{max_chars} characters"})
    # Only a top-level session may rename itself: a sub-agent's title is its
    # (parent, title) continuation address for sys_session_send, so a child
    # rename would corrupt sibling addressing. Refuse explicitly, matching
    # the old seed-gated endpoint's response for child sessions.
    try:
        info_response = await _get_session_metadata(server_client, conversation_id, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if info_response.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {info_response.status_code}",
                "detail": info_response.text[:200],
            }
        )
    try:
        info_payload = info_response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_rename returned invalid JSON: {exc}"})
    # Fail closed: only a payload that positively shows a parentless session
    # may proceed — a malformed or version-skewed snapshot must not let a
    # child rename slip through and corrupt its continuation address. Exactly
    # None means top-level; a non-empty string means child; anything else
    # (empty string, wrong type) is malformed and blocks the rename.
    if not isinstance(info_payload, dict) or "parent_session_id" not in info_payload:
        return json.dumps(
            {"error": "sys_session_rename could not verify the session is top-level"}
        )
    parent_session_id = info_payload["parent_session_id"]
    if parent_session_id is not None:
        if isinstance(parent_session_id, str) and parent_session_id:
            return json.dumps({"renamed": False, "title": None, "reason": "not_top_level"})
        return json.dumps(
            {"error": "sys_session_rename could not verify the session is top-level"}
        )
    try:
        response = await server_client.post(
            f"{_session_url(conversation_id)}/agent-title",
            json={"title": normalized_title},
            timeout=90.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {response.status_code}",
                "detail": response.text[:200],
            }
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_rename returned invalid JSON: {exc}"})
    if not isinstance(payload, dict):
        return json.dumps({"error": "sys_session_rename returned a non-object response"})
    if payload.get("renamed") is False:
        return json.dumps(payload)
    updated_title = payload.get("title")
    if not isinstance(updated_title, str):
        return json.dumps({"error": "sys_session_rename response omitted the updated title"})
    return json.dumps({"renamed": True, "title": updated_title, "reason": None})


async def _report_scheduled_run_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Record the calling session's scheduled-run outcome through the server API."""
    tool = SysScheduledRunReportTool.name()
    if server_client is None or conversation_id is None:
        return json.dumps({"error": f"{tool} requires server access and a session id"})
    outcome, reason = args.get("outcome"), args.get("reason")
    if outcome not in ("blocked", "failed"):
        return json.dumps({"error": f"{tool} outcome must be 'blocked' or 'failed'"})
    max_chars = AGENT_REPORTED_REASON_MAX_CHARS
    if not isinstance(reason, str) or not reason.strip() or len(reason) > max_chars:
        return json.dumps({"error": f"{tool} requires a 'reason' of 1-{max_chars} characters"})
    if "\n" in reason or "\r" in reason:
        return json.dumps({"error": f"{tool} reason must be a single line"})
    try:
        response = await server_client.post(
            f"{_session_url(conversation_id)}/scheduled-run-outcome",
            json={"outcome": outcome, "reason": reason},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"{tool} failed: {exc}"})
    # A server older than the route answers as it does for any unknown path.
    if _is_unrouted(response):
        return json.dumps({"recorded": False, "reason": "server_unsupported"})
    if response.status_code >= 400:
        return json.dumps(
            {"error": f"{tool} returned {response.status_code}", "detail": response.text[:200]}
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"{tool} returned invalid JSON: {exc}"})
    return json.dumps(payload)


async def _collect_sub_agents(
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> list[dict[str, str | None]]:
    """
    Collect the caller's named-sub-agent view via ``GET .../child_sessions``.

    Returns ``[{"agent", "title", "conversation_id"}, ...]``, skipping
    closed and titleless/colonless rows so they never re-surface to the
    LLM. Includes the caller's own children and, when the caller is
    itself a child (e.g. a user-added agent), its parent (surfaced as
    ``agent="main"``) and its siblings — so an added agent can still
    discover ``main`` and its session-mates. Best-effort: a failed
    lookup yields ``[]`` (or own-children-only) rather than raising.

    :param conversation_id: The caller session id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The sub-agent entries.
    """
    try:
        resp = await server_client.get(
            f"{_session_url(conversation_id)}/child_sessions",
            params={"limit": 100},
            timeout=30.0,
        )
    except Exception:  # noqa: BLE001
        return []
    if resp.status_code != 200:
        return []
    result = _child_rows_to_entries(resp.json().get("data", []))

    # If the caller is itself a child, surface main + siblings too.
    parent_id = await _session_parent_id(conversation_id, server_client)
    if parent_id is not None:
        result.append({"agent": "main", "title": None, "conversation_id": parent_id})
        try:
            sib_resp = await server_client.get(
                f"{_session_url(parent_id)}/child_sessions",
                params={"limit": 100},
                timeout=30.0,
            )
            if sib_resp.status_code == 200:
                for entry in _child_rows_to_entries(sib_resp.json().get("data", [])):
                    # Exclude the caller itself from its own sibling list.
                    if entry["conversation_id"] != conversation_id:
                        result.append(entry)
        except Exception:
            _logger.debug(
                "sys_session_list sibling enrichment failed for parent %s",
                parent_id,
                exc_info=True,
                extra={"session_id": conversation_id},
            )
    return result


async def _resolve_runner_online_map(
    rows: list[_JsonObject],
    server_client: httpx.AsyncClient,
) -> dict[str, bool | None]:
    """
    Resolve live connectivity for the unique runners bound across rows.

    Checks each distinct ``runner_id`` once (sessions frequently share a
    runner) so the status round-trips scale with the number of runners,
    not the number of sessions. Best-effort per runner via
    :func:`_runner_online_or_none`.

    :param rows: Session rows from ``GET /v1/sessions``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: Map of ``runner_id`` → online bool (or ``None`` if the
        lookup was inconclusive).
    """
    unique_ids: list[str] = []
    seen: set[str] = set()
    for r in rows:
        rid = r.get("runner_id")
        if isinstance(rid, str) and rid and rid not in seen:
            seen.add(rid)
            unique_ids.append(rid)
    # Spread the lookups so one tool call can't burst the server (and the
    # caller's per-user rate limit) with a status call per runner at once.
    concurrency = asyncio.Semaphore(_RUNNER_STATUS_CONCURRENCY)

    async def _bounded_lookup(runner_id: str) -> bool | None:
        async with concurrency:
            return await _runner_online_or_none(runner_id, server_client)

    results = await asyncio.gather(*(_bounded_lookup(rid) for rid in unique_ids))
    # strict=True: results is gathered in unique_ids order, so lengths
    # match by construction — assert it rather than silently truncating.
    return dict(zip(unique_ids, results, strict=True))


def _session_row_signals(row: _JsonObject) -> _JsonObject:
    """What a ``GET /v1/sessions`` row says its session is doing or waiting for."""
    prompts = row.get("pending_elicitations_count")
    on_web = isinstance(prompts, int) and prompts > 0
    # Why a running session with no web prompt is parked: a prompt only its terminal shows,
    # or a provider retry, which asks nobody.
    parked = not on_web and row.get("status") == "running"
    reason = _optional_string(row.get("blocked_on")) if parked else None
    signals: _JsonObject = {
        "turn_state": _session_turn_state(
            row.get("status"), prompt_waiting=on_web or blocked_on_asks_person(reason)
        )
    }
    if reason:
        signals["blocked_on"] = reason
    if row.get("background_work_running") is True:
        signals["background_work_running"] = True
    return signals


async def _collect_global_sessions(
    server_client: httpx.AsyncClient,
    agent_name: object,
    *,
    conversation_id: str | None = None,
    include_archived: bool = False,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    scope_locally: bool,
    viewer_id: str | None,
    project: str | None = None,
    after: str | None,
    limit: int,
) -> _DiscoveryPage:
    """
    Fetch the global session list via ``GET /v1/sessions``.

    Projects each listed session to ``{session_id, agent_name, title,
    status, turn_state, runner_id, runner_online, parent_session_id}``.
    ``runner_online`` holds :data:`_RUNNER_ONLINE_SIZING_PLACEHOLDER` until
    :func:`_fill_returned_runner_online` resolves it for the rows that
    survive paging. An optional ``agent_name``
    filters the list server-side. Permission-bounded by the server (the
    runner's request carries the owning user's identity). Best-effort:
    returns ``[]`` on a fetch failure.

    An archive-inclusive ``mine``/``shared`` listing against a server that does
    not advertise ``session_list_scoped_archives`` lists ``all`` and keeps the
    rows whose ``owner`` matches the scope (see :func:`_session_row_in_scope`).
    The caller resolves capabilities and identity once before paging, failing
    closed when the identity cannot be read.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter; applied only when a
        non-empty string.
    :param conversation_id: Calling session for the orchestration source header, if known.
    :param include_archived: Also return archived sessions, each marked
        ``archived``.
    :param visibility: The server's ownership filter. ``"mine"`` (the
        sidebar's default) keeps other users' sessions out of an agent's
        view; ``"shared"`` / ``"all"`` rows also carry ``owner``.
    :param scope_locally: Apply the legacy archive ownership filter with *viewer_id*.
    :param viewer_id: Resolved caller identity; ``None`` on an unauthenticated server.
    :param after: Server cursor from the previous page, if any.
    :param limit: Maximum number of source rows to fetch.
    :returns: Projected global session entries and continuation metadata.
    """
    server_visibility = visibility
    if scope_locally:
        # An older server drops archived rows under mine/shared, which would
        # hide a trigger manager's archived workers. List every accessible
        # session as before and apply the scope here, as the sidebar does.
        server_visibility = "all"
        limit = _AGENT_LIST_PAGE_LIMIT
    params: dict[str, str | int] = {
        "limit": limit,
        "order": "desc",
        "visibility": server_visibility,
    }
    if project is not None:
        params["project"] = project
    if isinstance(agent_name, str) and agent_name:
        params["agent_name"] = agent_name
    if include_archived:
        params["include_archived"] = "true"
    if after is not None:
        params["after"] = after
    try:
        resp = await server_client.get(
            "/v1/sessions",
            params=params,
            headers={ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None,
            timeout=30.0,
        )
    except Exception:  # noqa: BLE001
        return _DiscoveryPage([], False, failed=True)
    page = _discovery_response_page(resp, sent_cursor=after)
    if page.failed or page.cursor_expired:
        return page
    rows = page.rows
    if scope_locally:
        rows = [r for r in rows if _session_row_in_scope(r, viewer_id, visibility)]
    return _DiscoveryPage(
        [
            {
                "session_id": r.get("id"),
                # Hide the internal ``-native-ui`` wrapper name (e.g.
                # ``pi-native-ui`` -> ``Pi``) in the global listing too, matching
                # ``sys_session_get_info``. The server-side ``agent_name`` filter
                # above still receives the caller's raw argument unchanged.
                "agent_name": public_agent_name(_optional_string(r.get("agent_name"))),
                "title": r.get("title"),
                "status": r.get("status"),
                **_session_row_signals(r),
                "runner_id": r.get("runner_id"),
                "runner_online": _RUNNER_ONLINE_SIZING_PLACEHOLDER,
                "parent_session_id": r.get("parent_session_id"),
                "family": r.get("family"),
                "created_by_session_id": (_string_mapping(r.get("labels")) or {}).get(
                    CREATED_BY_SESSION_LABEL_KEY
                ),
                # Unix seconds, as sys_session_get_info reports them, so an agent can
                # keep only sessions active within a time window.
                **{
                    key: r[source]
                    for key, source in (
                        ("created_at", "created_at"),
                        ("last_activity_at", "updated_at"),
                    )
                    if isinstance(r.get(source), (int, float))
                },
                # Only an archive-inclusive listing can return archived rows.
                **({"archived": r.get("archived") is True} if include_archived else {}),
                # Every "mine" row is the caller's; elsewhere an agent must be
                # able to tell another user's session from its own.
                **(
                    {"owner": r.get("owner")}
                    if visibility != _SESSION_LIST_DEFAULT_VISIBILITY
                    else {}
                ),
            }
            for r in rows
        ],
        page.has_more,
        page.next_after,
        # The fallback filters rows locally; older servers page by row id.
        row_cursors=scope_locally,
    )


async def _server_scopes_archives(server_client: httpx.AsyncClient) -> bool:
    """
    Whether ``GET /v1/sessions`` applies ``include_archived`` to mine/shared.

    Servers advertise it as ``session_list_scoped_archives`` in ``GET /v1/info``;
    an unreadable info response counts as unsupported, which only costs the
    slower local scoping in :func:`_collect_global_sessions`.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True`` when the server scopes archive-inclusive listings itself.
    """
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        body = info.json() if info.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False
    return isinstance(body, dict) and body.get("session_list_scoped_archives") is True


async def _session_list_viewer(
    server_client: httpx.AsyncClient,
) -> tuple[bool, str | None]:
    """
    Resolve the caller's user id via ``GET /v1/me`` for local scoping.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``(True, user_id)`` on success, where ``user_id`` is ``None`` on
        a server without authentication; ``(False, None)`` when the identity
        cannot be read, so the caller fails closed instead of guessing.
    """
    try:
        resp = await server_client.get("/v1/me", timeout=30.0)
        body = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False, None
    # Only an explicit null means "no authentication"; a missing key is a
    # malformed answer, and treating it as anonymous would let an admin's
    # access to other users' sessions pass as ownership.
    if not isinstance(body, dict) or "user_id" not in body:
        return False, None
    user_id = body["user_id"]
    if user_id is not None and (not isinstance(user_id, str) or not user_id):
        return False, None
    return True, user_id


def _session_row_in_scope(row: _JsonObject, viewer_id: str | None, visibility: str) -> bool:
    """
    Whether a ``visibility=all`` row belongs to the ``mine`` / ``shared`` scope.

    Matches the server's own scoping: ``mine`` is an ownership grant held by the
    viewer, and ``shared`` is everything else the viewer can access. Only the
    row's ``owner`` counts, never ``permission_level``, because an admin's
    elevated level does not make another user's session (or one whose owner was
    deleted) theirs. A server without authentication has no ownership scopes
    and lists every session for both.

    :param row: One ``GET /v1/sessions?visibility=all`` row.
    :param viewer_id: The caller's user id, or ``None`` when ``GET /v1/me``
        reported an unauthenticated server.
    :param visibility: ``"mine"`` or ``"shared"``.
    :returns: ``True`` when the row is in the requested scope.
    """
    if viewer_id is None:
        return True
    owned = row.get("owner") == viewer_id
    return owned if visibility == "mine" else not owned


def _child_rows_to_entries(
    rows: list[_JsonObject],
) -> list[dict[str, str | None]]:
    """
    Map ``child_sessions`` rows to ``sys_session_list`` entries.

    Skips closed and titleless/colonless rows. The server already
    parses ``tool``/``session_name`` from the title (including the
    ``"ui:<agent>:<label>"`` form), so those are reused.

    :param rows: ``data`` rows from ``GET .../child_sessions``.
    :returns: ``[{"agent", "title", "conversation_id"}, ...]``.
    """
    entries: list[dict[str, str | None]] = []
    for row in rows:
        title = _optional_string(row.get("title"))
        labels = _string_mapping(row.get("labels"))
        if (
            not title
            or ":" not in title
            or is_session_closed(labels, title, conversation_id=_optional_string(row.get("id")))
        ):
            continue
        entries.append(
            {
                "agent": _optional_string(row.get("tool")),
                "title": _optional_string(row.get("session_name")),
                "conversation_id": _optional_string(row.get("id")),
            }
        )
    return entries


async def _session_parent_id(
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str | None:
    """
    Return a session's ``parent_session_id`` (None if top-level/unknown).

    Used to decide whether the caller is itself a child — i.e. a
    user-added agent that should also see ``main`` + siblings. Best-
    effort: returns ``None`` on any read failure rather than raising.

    :param conversation_id: The session to inspect.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parent session id, or ``None``.
    """
    try:
        snap = await _get_session_metadata(server_client, conversation_id, timeout=30.0)
    except Exception:  # noqa: BLE001
        return None
    if snap.status_code != 200:
        return None
    parent = snap.json().get("parent_session_id")
    return parent if isinstance(parent, str) and parent else None


async def _session_get_history_via_rest(
    args: _JsonObject,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Read a target session's recent items via ``GET .../items``.

    Mirrors :class:`SysSessionGetHistoryTool`: returns
    ``{"conversation_id", "agent", "title", "items"}`` with items in
    chronological order. The target's ``agent``/``title`` come from its
    session snapshot. Maps a 404 to ``session_not_found`` and a
    403/401 to ``session_out_of_tree`` (the server denied read access,
    so from the caller's vantage the target is outside the sessions it
    may read).

    :param args: Parsed tool arguments; requires ``conversation_id``,
        optional ``tail_items``, ``content_max_chars``, and
        ``content_offset_chars``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON peek result, or a JSON error object.
    """
    target_id = args.get("conversation_id")
    if not isinstance(target_id, str) or not target_id:
        return json.dumps(
            {"error": "sys_session_get_history requires a non-empty 'conversation_id' string"}
        )
    tail_items = _clamp_tail_items(args.get("tail_items", _HISTORY_DEFAULT_TAIL))
    if isinstance(tail_items, str):
        return tail_items
    content_max_chars = _clamp_history_content_chars(
        args.get("content_max_chars", _ACTIVITY_MAX_CHARS),
    )
    if isinstance(content_max_chars, str):
        return content_max_chars
    content_max_chars = _bound_history_content_chars(
        tail_items=tail_items,
        content_max_chars=content_max_chars,
    )
    content_offset_chars = _clamp_history_offset_chars(args.get("content_offset_chars", 0))
    if isinstance(content_offset_chars, str):
        return content_offset_chars
    try:
        resp = await server_client.get(
            f"{_session_url(target_id)}/items",
            params={"limit": tail_items, "order": "desc"},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_get_history failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_session_get_history returned {resp.status_code}"})
    data: list[_JsonObject] = resp.json().get("data", [])
    # ``order="desc"`` returns newest-first; reverse to chronological so
    # the LLM reads top-to-bottom (matches the in-process peek).
    items: list[_JsonObject] = [
        _project_api_item(it, max_chars=content_max_chars, offset_chars=content_offset_chars)
        for it in reversed(data)
    ]
    meta = await _fetch_peek_meta(target_id, server_client)
    # Load the server's pending-index helpers only when a history tool needs them.
    from omnigent.runtime import pending_elicitations

    # A parked elicitation never lands in the conversation store (it
    # lives only in the Omnigent server's pending-elicitations index, replayed
    # on the snapshot), so append the snapshot's outstanding prompts
    # after the stored tail — they are the sub-agent's most recent act.
    items.extend(
        pending_elicitations.project_for_peek(event) for event in meta.pending_elicitations
    )
    return json.dumps(
        {
            "conversation_id": target_id,
            "agent": meta.agent,
            "title": meta.title,
            "items": items,
        }
    )


async def _fetch_close_target(
    target_id: str,
    server_client: httpx.AsyncClient,
) -> _JsonObject | str:
    """
    Fetch + status-classify the close target's session snapshot.

    :param target_id: The conversation id to close, e.g. ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parsed snapshot dict on HTTP 200; otherwise a JSON
        error string (``session_not_found`` for 404,
        ``session_out_of_tree`` for 401/403, a generic status error
        otherwise) suitable for returning verbatim to the LLM.
    """
    try:
        snap = await _get_session_metadata(server_client, target_id, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if snap.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_id})
    if snap.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if snap.status_code != 200:
        return json.dumps({"error": f"sys_session_close returned {snap.status_code}"})
    body = _string_object_dict(snap.json())
    if body is None:
        return json.dumps({"error": "sys_session_close returned malformed session data"})
    return body


async def _close_tree_scope_error(
    target_snap: _JsonObject,
    caller_conversation_id: str,
    target_id: str,
    server_client: httpx.AsyncClient,
) -> str | None:
    """
    Enforce the close tool's spawn-tree gate over REST.

    Mirrors the in-process :func:`_resolve_session_call` check: the
    target must share the caller's ``root_conversation_id`` and must be
    a sub-agent (have a parent). The caller's own root is resolved via
    its session snapshot — a session can always read itself, so this is
    a 200 on the happy path; a non-200 is surfaced as an error rather
    than failing open. A ``None`` root on either side is treated as
    out-of-tree (never a match).

    :param target_snap: The close target's session snapshot dict (from
        :func:`_fetch_close_target`), carrying ``root_conversation_id``
        and ``parent_session_id``.
    :param caller_conversation_id: The calling session's own id, e.g.
        ``"conv_caller"``.
    :param target_id: The target conversation id, echoed into errors,
        e.g. ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``None`` when the target is in-tree and a sub-agent;
        otherwise a JSON error string (``session_out_of_tree`` or
        ``session_not_a_sub_agent``).
    """
    try:
        caller_snap = await _get_session_metadata(
            server_client, caller_conversation_id, timeout=30.0
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if caller_snap.status_code != 200:
        return json.dumps(
            {
                "error": "sys_session_close could not resolve caller session "
                f"{caller_conversation_id!r}"
            }
        )
    caller_root = caller_snap.json().get("root_conversation_id")
    target_root = target_snap.get("root_conversation_id")
    if caller_root is None or target_root != caller_root:
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if target_snap.get("parent_session_id") is None:
        return json.dumps({"error": "session_not_a_sub_agent", "conversation_id": target_id})
    return None


async def _session_close_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Close a target sub-agent via ``GET`` snapshot + ``PATCH`` metadata.

    Mirrors :class:`SysSessionCloseTool` — including its tree-scoping:
    close is a write, so the target MUST share the caller's spawn tree
    (same ``root_conversation_id``) and MUST itself be a sub-agent (have
    a parent). Without this the REST path would let an agent tombstone
    any session it merely has edit access to — e.g. a sub-agent in one
    of the caller's *other*, unrelated spawn trees — which the in-process
    path forbids. The gate lives in the close tool (via
    :func:`_close_tree_scope_error`), not the PATCH route, because the
    route is a general title/metadata mutator; only the close tool
    carries the spawn-tree contract.

    On success marks the child with ``omnigent.closed=true`` and
    rewrites its internal title to ``"<agent>:<title>:closed:<id>"`` so
    future ``sys_session_send`` calls with the same ``(agent, title)``
    create a fresh child.

    :param args: Parsed tool arguments; requires ``conversation_id``.
    :param conversation_id: The calling session's own id, e.g.
        ``"conv_caller"``. Used to resolve the caller's spawn-tree root
        for the tree-scope check.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON ``{"closed": true, ...}`` on success; a JSON error
        object otherwise: ``session_not_found`` (404),
        ``session_out_of_tree`` (403/401, or the target's root differs
        from the caller's), or ``session_not_a_sub_agent`` (the target
        is a top-level session, not a sub-agent).
    """
    target_id = args.get("conversation_id")
    if not isinstance(target_id, str) or not target_id:
        return json.dumps(
            {"error": "sys_session_close requires a non-empty 'conversation_id' string"}
        )
    target_snap = await _fetch_close_target(target_id, server_client)
    if isinstance(target_snap, str):
        return target_snap
    scope_error = await _close_tree_scope_error(
        target_snap, conversation_id, target_id, server_client
    )
    if scope_error is not None:
        return scope_error
    parsed = _parse_session_title(_optional_string(target_snap.get("title")), target_id)
    if parsed.agent is None or parsed.title is None:
        return json.dumps({"error": "session_not_a_sub_agent", "conversation_id": target_id})
    # The server's own id spelling, so every reader finds this row's suffix.
    canonical_id = _optional_string(target_snap.get("id")) or target_id
    new_title = f"{parsed.agent}:{parsed.title}{_CLOSED_TITLE_INFIX}{canonical_id}"
    try:
        patch = await server_client.patch(
            f"{_session_url(target_id)}",
            json={
                "title": new_title,
                "labels": {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                # archived=True triggers the server's _spawn_archive_stop reaper,
                # which stops the child's harness / tmux / bridge cluster.
                # Without this the child's OS-process cluster is never reaped.
                "archived": True,
            },
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if patch.status_code != 200:
        return json.dumps({"error": f"sys_session_close returned {patch.status_code}"})
    return json.dumps(
        {
            "closed": True,
            "conversation_id": target_id,
            "agent": parsed.agent,
            "title": parsed.title,
        }
    )


@dataclass
class _PeekMeta:
    """
    Session metadata peek reads off the target's ``GET /v1/sessions/{id}``.

    :param agent: Parsed agent/tool segment of the title, e.g.
        ``"researcher"``; ``None`` when the title isn't sub-agent-shaped.
    :param title: Parsed instance label segment, e.g. ``"auth"``;
        ``None`` in the same case.
    :param pending_elicitations: Outstanding
        ``response.elicitation_request`` event payloads the target is
        parked on, replayed on the snapshot from the Omnigent server's
        :mod:`omnigent.runtime.pending_elicitations` index. Empty list
        when the target has none (or the snapshot couldn't be read).
    """

    agent: str | None
    title: str | None
    pending_elicitations: list[_JsonObject]


async def _fetch_peek_meta(
    target_id: str,
    server_client: httpx.AsyncClient,
) -> _PeekMeta:
    """
    Fetch a session's title + pending elicitations for peek output.

    One snapshot read serves both peek's ``agent``/``title`` labels and
    the parked-elicitation items it appends. Best-effort: returns empty
    fields when the snapshot can't be read, so a miss degrades
    gracefully (peek still returns the stored item tail) rather than
    failing the whole call.

    :param target_id: The session whose snapshot to read.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parsed title plus any outstanding elicitation
        payloads (all empty/``None`` on any miss).
    """
    try:
        snap = await _get_session_metadata(server_client, target_id, timeout=30.0)
        body = _string_object_dict(snap.json()) if snap.status_code == 200 else None
    except Exception:  # noqa: BLE001
        body = None
    if body is None:
        return _PeekMeta(agent=None, title=None, pending_elicitations=[])
    parsed = _parse_session_title(_optional_string(body.get("title")), target_id)
    raw_pending = body.get("pending_elicitations")
    pending = _json_object_list(raw_pending)
    return _PeekMeta(agent=parsed.agent, title=parsed.title, pending_elicitations=pending)


async def execute_tool(
    *,
    tool_name: str,
    arguments: str,
    server_client: httpx.AsyncClient | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    runner_workspace: Path | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    mcp_manager: RunnerMcpManager | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None = None,
    harness_client: httpx.AsyncClient | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    request_compaction: Callable[[str], _JsonObject] | None = None,
    call_id: str | None = None,
    invocation_id: str | None = None,
    caller_user_id: str | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    watch_approval_checked: bool = False,
    guarded_task_change: bool = False,
    session_inboxes: Mapping[str, asyncio.Queue[_JsonObject]] | None = None,
) -> str:
    """
    Execute a tool and return the output string.

    Pure execution — does NOT post the result to the harness.
    Used by ``dispatch_tool_locally`` (which adds the harness
    POST) and by ``_spawn_async_tool`` background tasks (which
    push to the inbox queue instead).

    :param tool_name: Tool to execute, e.g. ``"sys_os_shell"``.
    :param arguments: JSON-encoded arguments string.
    :param publish_event: Callback that puts an SSE event on the
        runner's per-session outbound queue. ``None`` from
        dispatch sites that don't need event emission (e.g.
        async background tools).
    :param resource_registry: Optional session-resource registry used to
        observe tool-launched terminals through the same lifecycle path as
        runner-launched terminals.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. Forwarded to ``_execute_os_env_tool``
        so that ``sys_os_write`` and ``sys_os_edit`` calls record changed
        paths for the ``GET …/changes`` endpoint. ``sys_os_shell`` is
        not tracked — shell side-effects cannot be attributed to a session.
    :param effective_harness: Harness the session actually runs, when the
        caller knows it (the server's per-session override outranks the
        spec's declaration). Decides whether the native relay's
        unconditional ``sys_os_*`` counts toward the granted surface.
    :param wake_on_async_result: Callback a ``sys_call_async`` background
        task invokes after queueing its completed or failed result, so the
        runner can wake a session that is no longer in a turn.
    :param request_compaction: Queue compaction for the calling session once its
        current turn finishes; unavailable when the runner cannot schedule it.
    :param call_id: The harness's tool call ID, when the caller has one; the
        journal tools key their writes on it.
    :param invocation_id: The harness's output item ID for this call (see
        :func:`get_item_id`), when the caller has one; the space tools key derived
        operation IDs on it.
    :param session_workspace: The session's own server-stored workspace, e.g.
        ``Path("/repo")``; ``None`` when it has none, or
        :data:`UNKNOWN_SESSION_WORKSPACE` when it could not be read. Bounds
        ``sys_files_upload`` reads; unlike ``runner_workspace`` it never falls
        back to the runner's.
    :returns: Tool output string.
    """
    if not arguments.strip():
        return json.dumps({"error": "malformed JSON arguments"})
    args, error = parse_json_object_arguments(arguments)
    if error is not None:
        return json.dumps({"error": error})
    assert args is not None
    if tool_name == FACTORY_IMAGE_UPLOAD_TOOL:
        if not all(args.get(key) for key in ("factory_project_id", "factory_ticket_id")):
            return "Error: factory_project_id and factory_ticket_id must be provided together"
        tool_name = UploadFileTool.name()
    # MCP dispatch resolves the target against the spec inside the MCP
    # manager; every other branch is gated on the spec's granted surface.
    if mcp_manager is None:
        refusal = _ungranted_tool_reason(tool_name, agent_spec, effective_harness)
        if refusal is not None:
            return json.dumps({"error": refusal})
    from omnigent.sandbox.copy_on_write import has_copy_on_write

    disposable = has_copy_on_write(getattr(agent_spec, "os_env", None)) or bool(
        resource_registry is not None
        and conversation_id is not None
        and resource_registry.uses_copy_on_write(conversation_id)
    )
    if disposable and (
        tool_name in _SKILL_TOOLS
        or tool_name in {UploadFileTool.name(), "sys_agent_download", "sys_agent_list"}
        or (tool_name == "sys_session_create" and args.get("config_path"))
    ):
        return json.dumps(
            {
                "error": f"{tool_name} does not yet support copy_on_write environments; "
                "use sys_os_* tools and an inherited terminal for filesystem operations"
            }
        )
    try:
        if mcp_manager is not None:
            # All MCP tool calls are routed through the AP server's
            # /mcp endpoint, which enforces TOOL_CALL and TOOL_RESULT
            # policies centrally before forwarding to the runner's
            # /mcp/execute. No runner-side policy gate needed.
            if agent_spec is None:
                return "Error: agent_spec not available for MCP dispatch"
            output = await mcp_manager.call_tool(agent_spec, tool_name, args)
        elif tool_name in _OS_ENV_TOOLS:
            output = await _execute_os_env_tool(
                tool_name,
                args,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                runner_workspace=runner_workspace,
                filesystem_registry=filesystem_registry,
                bundle_dir=(
                    None
                    if local_tool_workdir is _UNSET_LOCAL_TOOL_WORKDIR
                    else cast(Path | None, local_tool_workdir)
                ),
                effective_harness=effective_harness,
            )
        elif tool_name in _REST_TOOLS:
            output = await _execute_rest_tool(
                tool_name,
                args,
                server_client,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
        elif tool_name in _FILE_TOOLS:
            output = await _execute_file_tool(
                tool_name,
                args,
                server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                session_workspace=session_workspace,
                resource_registry=resource_registry,
            )
        elif tool_name in _TERMINAL_TOOLS:
            output = await _execute_terminal_tool(
                tool_name,
                args,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                runner_workspace=runner_workspace,
                session_inbox=session_inbox,
                publish_event=publish_event,
            )
        elif tool_name in _ASYNC_INBOX_TOOLS:
            output = await _execute_async_inbox_tool(
                tool_name,
                args,
                session_inbox=session_inbox,
                session_async_tasks=session_async_tasks,
                harness_client=harness_client,
                server_client=server_client,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                agent_name=agent_name,
                runner_workspace=runner_workspace,
                local_tool_workdir=local_tool_workdir,
                mcp_manager=mcp_manager,
                filesystem_registry=filesystem_registry,
                effective_harness=effective_harness,
                wake_on_async_result=wake_on_async_result,
                session_workspace=session_workspace,
                caller_user_id=caller_user_id,
            )
        elif tool_name in _SUBAGENT_TOOLS:
            output = await _execute_subagent_tool(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                publish_event=publish_event,
                session_inbox=session_inbox,
            )
        elif tool_name in _LIST_MODELS_TOOLS:
            output = await _execute_list_models_tool(agent_spec=agent_spec)
        elif tool_name == SysSessionMessageTool.name():
            output = await _execute_session_message(
                args, server_client=server_client, conversation_id=conversation_id
            )
        elif tool_name == SysSessionLinkPrTool.name():
            from omnigent.runner.session_link_pr import execute_link_pr_tool

            output = await execute_link_pr_tool(args, server_client, conversation_id)
        elif tool_name in _PROJECT_TOOLS:
            from omnigent.runner.session_projects import (
                execute_project_list,
                execute_project_update,
                execute_session_update,
            )

            execute = {
                SysProjectListTool.name(): execute_project_list,
                SysSessionUpdateTool.name(): execute_session_update,
                SysProjectUpdateTool.name(): execute_project_update,
            }[tool_name]
            output = await execute(args, server_client, conversation_id)
        elif tool_name in _SESSION_CREATE_TOOLS:
            output = await _execute_session_create(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                publish_event=publish_event,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
            )
        elif tool_name in _UI_TOOLS:
            output = await _open_file_via_rest(args, conversation_id, server_client)
        elif tool_name == SysSessionCompactTool.name():
            if args:
                output = json.dumps({"error": "sys_session_compact takes no arguments"})
            elif not conversation_id:
                output = json.dumps({"error": "sys_session_compact requires a session id"})
            elif request_compaction is None:
                output = json.dumps({"error": "sys_session_compact is unavailable on this runner"})
            else:
                output = json.dumps(request_compaction(conversation_id))
        elif tool_name == SysSessionRenameTool.name():
            output = await _rename_current_session_via_rest(
                args,
                conversation_id,
                server_client,
            )
        elif tool_name == SysScheduledRunReportTool.name():
            output = await _report_scheduled_run_via_rest(args, conversation_id, server_client)
        elif tool_name in _SESSION_QUERY_TOOLS:
            output = await _execute_session_query_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
                agent_spec=agent_spec,
            )
        elif tool_name in _WEB_FETCH_TOOLS:
            output = await _execute_web_fetch_tool(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                task_id=task_id,
                publish_event=publish_event,
                session_inbox=session_inbox,
            )
        elif tool_name in _WEB_SEARCH_TOOLS:
            output = await _execute_web_search_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _WEB_READ_TOOLS:
            output = await _execute_web_read_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _NIMBLE_RESEARCH_TOOLS:
            output = await _execute_nimble_research_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _NIMBLE_EXTRACT_TOOLS:
            output = await _execute_nimble_extract_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _HINDSIGHT_TOOLS:
            output = await _execute_hindsight_tool(
                args,
                tool_name=tool_name,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _TIMER_TOOLS:
            if tool_name == "sys_timer_set":
                output = await _execute_timer_set(
                    args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                    caller_user_id=caller_user_id,
                )
            else:
                output = await _execute_timer_cancel(
                    args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                )
        elif tool_name in _WATCH_TOOLS:
            from omnigent.runner.watch import execute_watch_cancel, execute_watch_set

            if tool_name == "sys_watch_set":
                output = await execute_watch_set(
                    args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                    runner_workspace=runner_workspace,
                    agent_spec=agent_spec,
                    session_inbox=session_inbox,
                    session_inboxes=session_inboxes,
                    watch_approval_checked=watch_approval_checked,
                )
            else:
                output = await execute_watch_cancel(
                    args,
                    conversation_id=conversation_id,
                )
        elif tool_name in _TASK_LIFECYCLE_TOOLS:
            output = await _execute_task_lifecycle_tool(
                args,
                session_async_tasks=session_async_tasks,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _SKILL_TOOLS:
            output = _execute_skill_tool(
                tool_name,
                args,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                workflows_enabled=await server_workflows_enabled(server_client),
                session_triggers_enabled=await server_session_triggers_enabled(server_client),
                session_skills=(
                    latest_session_skills(conversation_id) if conversation_id else frozenset()
                ),
            )
        elif tool_name in _COMMENT_TOOLS:
            output = await _execute_comment_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _AGENT_TOOLS:
            output = await _execute_agent_tool(
                tool_name,
                args,
                server_client=server_client,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                runner_workspace=runner_workspace,
            )
        elif tool_name in _POLICY_TOOLS:
            output = await _execute_policy_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _SCHEDULED_TASK_TOOLS:
            output = await _execute_scheduled_task_tool(
                tool_name,
                arguments,
                guarded_task_change=guarded_task_change,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _JOURNAL_TOOLS:
            output = await execute_journal_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
                call_id=call_id,
                publish_event=publish_event,
            )
        elif tool_name in _SPACE_TOOLS:
            output = await execute_space_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
                call_id=call_id,
                invocation_id=invocation_id,
            )
        elif tool_name in _USER_INBOX_TOOLS:
            output = await _execute_user_inbox_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _MEMORY_TOOLS and _memory_tool_on(agent_spec, tool_name):
            output = await _execute_memory_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _BROWSER_TOOLS:
            output = await _execute_browser_tool(
                tool_name,
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                harness=(
                    _effective_harness_name(agent_spec, effective_harness)
                    if agent_spec is not None
                    else effective_harness
                ),
            )
        elif _is_spec_local_python_tool(tool_name, agent_spec):
            output = await _execute_local_python_tool(
                tool_name,
                arguments,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                runner_workspace=runner_workspace,
                local_tool_workdir=(
                    runner_workspace
                    if local_tool_workdir is _UNSET_LOCAL_TOOL_WORKDIR
                    else cast(Path | None, local_tool_workdir)
                ),
                caller_user_id=caller_user_id,
            )
        elif _is_uc_function_tool(tool_name, agent_spec):
            output = await _execute_uc_function_tool(tool_name, args, agent_spec=agent_spec)
        else:
            output = await _execute_spec_callable_tool(tool_name, args, agent_spec=agent_spec)
    except Exception as exc:
        _logger.exception(
            "tool %s failed",
            tool_name,
            extra={"session_id": conversation_id},
        )
        output = f"Error: {type(exc).__name__}: {exc}"

    if conversation_id and tool_name == "sys_os_shell":
        from omnigent.runner.pr_observer import observe_tool_completion

        await asyncio.to_thread(
            observe_tool_completion,
            conversation_id,
            tool_name=tool_name,
            arguments=args,
            result=output,
            successful=not output.startswith("Error:"),
            source="runner_shell",
        )
    return output


# Per-session leading-edge throttle for changed-files invalidation
# signals. A file-mutating tool publishes at most one
# ``session.changed_files.invalidated`` per this window; the web's
# react-query invalidation coalesces bursts and the end-of-turn trailing
# refetch backstops the final state. Leading (not trailing) so there is
# no timer to manage on the dispatch path.
_CHANGED_FILES_SIGNAL_THROTTLE_S = 0.75
# Bound the throttle map so a long-lived runner with churny session ids
# can't grow it without limit. Clearing past the cap only risks one extra
# (harmless) signal for sessions whose timestamp is dropped.
_CHANGED_FILES_SIGNAL_MAX_TRACKED = 4096
_changed_files_last_signal: dict[str, float] = {}
# Tools that can mutate the workspace filesystem. ``sys_os_shell`` is
# included because git-mode change detection derives from `git status`
# and shell edits are otherwise untracked.
_CHANGED_FILES_TOOLS = frozenset(
    {SysOsWriteTool.name(), SysOsEditTool.name(), SysOsShellTool.name()}
)


def _maybe_signal_changed_files(
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    *,
    now: float,
) -> None:
    """Publish a throttled ``session.changed_files.invalidated`` event.

    Tells the web to refetch the changed-files list (a coarse "something
    changed" signal — per-file events aren't available for git-mode
    workspaces). Leading-edge throttle keyed by session collapses a
    multi-file turn to roughly one refetch trigger.

    :param conversation_id: Session id, or ``None`` (no-op).
    :param publish_event: Per-session SSE emitter, or ``None`` (no-op).
    :param now: Monotonic timestamp, e.g. ``loop.time()``.
    """
    if conversation_id is None or publish_event is None:
        return
    last = _changed_files_last_signal.get(conversation_id, 0.0)
    if now - last < _CHANGED_FILES_SIGNAL_THROTTLE_S:
        return
    if len(_changed_files_last_signal) > _CHANGED_FILES_SIGNAL_MAX_TRACKED:
        _changed_files_last_signal.clear()
    _changed_files_last_signal[conversation_id] = now
    publish_event(
        conversation_id,
        {
            "type": "session.changed_files.invalidated",
            "session_id": conversation_id,
            "environment_id": "default",
        },
    )


async def dispatch_tool_locally(
    *,
    tool_name: str,
    call_id: str,
    arguments: str,
    response_id: str,
    harness_client: httpx.AsyncClient,
    server_client: httpx.AsyncClient | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    runner_workspace: Path | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    mcp_manager: RunnerMcpManager | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    caller_user_id: str | None = None,
    invocation_id: str | None = None,
) -> str:
    """Execute a tool once and POST its result to the harness.

    :param runner_workspace: Optional CLI launch workspace used to
        resolve placeholder cwd values for runner-owned filesystem
        tools.
    :param mcp_manager: When set, dispatch via
        :meth:`RunnerMcpManager.call_tool`. Caller (proxy_stream)
        passes this only for MCP-owned tools.
    :param session_inbox: Per-session asyncio queue for async tool
        completions. ``sys_call_async`` pushes results here;
        ``sys_read_inbox`` drains it.
    :param session_async_tasks: Per-session dict of handle_id →
        ``(Task, cancel_event)`` tuple. Used by ``sys_cancel_async``
        to signal cancellation via the event.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. Forwarded to ``execute_tool`` so that
        ``sys_os_write`` and ``sys_os_edit`` calls record changed paths
        for the ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used to
        observe tool-launched terminals.
    :param effective_harness: Harness the session actually runs, forwarded to
        ``execute_tool`` for the granted-surface check.
    :param wake_on_async_result: Forwarded to ``execute_tool`` so a
        ``sys_call_async`` result can wake the session after its turn ends.
    :param invocation_id: The event's output item ID (:func:`get_item_id`), forwarded
        to ``execute_tool``.
    :returns: The tool output string.
    """
    if not conversation_id:
        raise ValueError(
            "dispatch_tool_locally requires conversation_id to POST the "
            "harness session-keyed URL; got None/empty"
        )
    output = await execute_tool(
        tool_name=tool_name,
        arguments=arguments,
        server_client=server_client,
        terminal_registry=terminal_registry,
        resource_registry=resource_registry,
        agent_spec=agent_spec,
        conversation_id=conversation_id,
        task_id=task_id,
        agent_id=agent_id,
        agent_name=agent_name,
        runner_workspace=runner_workspace,
        local_tool_workdir=local_tool_workdir,
        mcp_manager=mcp_manager,
        session_inbox=session_inbox,
        session_async_tasks=session_async_tasks,
        harness_client=harness_client,
        filesystem_registry=filesystem_registry,
        publish_event=publish_event,
        effective_harness=effective_harness,
        wake_on_async_result=wake_on_async_result,
        call_id=call_id,
        invocation_id=invocation_id,
        caller_user_id=caller_user_id,
    )

    # A file-mutating tool just ran — nudge the web to refetch the
    # changed-files list (throttled, coalesced client-side).
    if tool_name in _CHANGED_FILES_TOOLS:
        _maybe_signal_changed_files(
            conversation_id,
            publish_event,
            now=asyncio.get_running_loop().time(),
        )

    # Retry only delivery: tools can have side effects. The harness ignores
    # duplicate call_ids, including when the first acknowledgement was lost.
    for attempt in range(2):
        try:
            resp = await harness_client.post(
                f"{_session_url(conversation_id)}/events",
                json={"type": "tool_result", "call_id": call_id, "output": output},
                timeout=30.0,
            )
            resp.raise_for_status()
            return output
        except Exception as exc:
            retryable = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
            )
            retry = attempt == 0 and retryable
            _logger.warning(
                "Runner local dispatch tool_result event failed for %s "
                "(call_id=%s, response_id=%s, attempt=%s, retry=%s): %s",
                tool_name,
                call_id,
                response_id,
                attempt + 1,
                retry,
                exc,
                extra={"session_id": conversation_id},
            )
            if retry:
                continue
            raise

    raise AssertionError("tool result delivery attempts exhausted")


# ── OS env tools (OSEnvironment-backed) ──────────────────


def _clone_os_env_spec(spec: OSEnvSpec) -> OSEnvSpec:
    """Return a defensive copy of an OSEnvSpec-like object.

    Uses :func:`dataclasses.replace` so any field added to
    :class:`OSEnvSandboxSpec` or :class:`OSEnvSpec` in the future is
    carried over automatically. Mutable list fields are copied
    explicitly so the clone and the original don't alias the same
    list (which would let one caller's later mutation leak into the
    other's view — a real hazard when the same parent spec is reused
    across many runner-local sys_os_* dispatches).

    Symmetric with :func:`omnigent.inner.terminal._clone_sandbox_spec`;
    both fixes close the same class of bug where hand-enumerated
    field copies silently drop newly-added security-critical fields
    such as ``egress_rules`` and ``egress_allow_private_destinations``.
    """
    sandbox = getattr(spec, "sandbox", None)
    sandbox_copy = None
    if sandbox is not None:
        sandbox_copy = dataclasses.replace(
            sandbox,
            read_paths=list(sandbox.read_paths) if sandbox.read_paths is not None else None,
            write_paths=list(sandbox.write_paths) if sandbox.write_paths is not None else None,
            write_files=list(sandbox.write_files) if sandbox.write_files is not None else None,
            cwd_allow_hidden=(
                list(sandbox.cwd_allow_hidden) if sandbox.cwd_allow_hidden is not None else None
            ),
            env_passthrough=(
                list(sandbox.env_passthrough) if sandbox.env_passthrough is not None else None
            ),
            egress_rules=list(sandbox.egress_rules) if sandbox.egress_rules is not None else None,
            git_ssh=list(sandbox.git_ssh) if sandbox.git_ssh is not None else None,
        )
    return dataclasses.replace(spec, sandbox=sandbox_copy)


def _runner_default_os_env_cwd(conversation_id: str | None) -> str:
    """Return the cwd for a default runner-owned primary OSEnv."""
    safe_conv = "default"
    if conversation_id:
        safe_conv = "".join(
            ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in conversation_id
        )
    root = Path(
        os.environ.get(
            "OMNIGENT_RUNNER_OS_ENV_ROOT",
            str(Path(tempfile.gettempdir()) / "omnigent-runner-os-envs"),
        )
    )
    cwd = root / safe_conv / "workspace"
    cwd.mkdir(parents=True, exist_ok=True)
    return str(cwd)


def _effective_runner_os_env_spec(
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None = None,
) -> OSEnvSpec:
    """
    Build the OSEnvSpec used by runner-local sys_os_* dispatch.

    Precedence (per
    designs/SESSION_WORKSPACE_SELECTION.md "How this maps onto runtime"):

    - When ``runner_workspace`` is set, it ALWAYS wins — whether
      the spec's cwd is relative, absolute, or unset. The runner
      workspace is the authoritative starting cwd for both
      CLI-launched sessions (CLI captures ``os.getcwd()`` and
      passes it via ``OMNIGENT_RUNNER_WORKSPACE``) and
      host-launched sessions (host applies the validated picked
      directory). The agent's spec ``cwd`` is treated as a
      boundary at session-create time, not a runtime override.
    - When ``runner_workspace`` is unset (pure local runs without
      the env var), the spec's cwd applies, with placeholder
      values (``.``, ``./``, ``""``, ``None``) substituted by
      a per-conversation tmpdir as before.

    :param agent_spec: Agent spec resolved for the current turn, or
        ``None`` when dispatch only has request-body hints.
    :param conversation_id: Conversation id used to derive the
        per-conversation fallback workspace, e.g. ``"conv_123"``.
    :param runner_workspace: Authoritative runtime cwd for the
        runner, sourced from ``OMNIGENT_RUNNER_WORKSPACE``.
        Overrides the spec's cwd when set.
    :returns: An ``OSEnvSpec`` with a concrete cwd.
    """
    from omnigent.inner.datamodel import OSEnvSpec

    configured = getattr(agent_spec, "os_env", None) if agent_spec is not None else None
    if configured is not None:
        spec = _clone_os_env_spec(configured)
        if runner_workspace is not None:
            # Runner workspace is authoritative — overrides whatever
            # the spec declared (relative or absolute).
            spec.cwd = str(runner_workspace)
        elif spec.cwd in _PLACEHOLDER_CWDS:
            # No runner workspace; spec is relative — fall back to
            # the per-conversation tmpdir so multiple sessions
            # don't collide on a shared default cwd.
            spec.cwd = _runner_default_os_env_cwd(conversation_id)
        return spec
    cwd = (
        str(runner_workspace)
        if runner_workspace is not None
        else _runner_default_os_env_cwd(conversation_id)
    )
    return OSEnvSpec(type="caller_process", cwd=cwd)


async def _read_os_env_text(os_env: OSEnvironment, path: str) -> str | None:
    """Return *path*'s complete UTF-8 text within the read cap, keeping its line endings.

    A one-byte probe skips binary files before their content is read.

    :param os_env: The :class:`~omnigent.inner.os_env.OSEnvironment` used for
        the current tool dispatch — reused to avoid opening a second connection.
    :param path: Path argument forwarded from the tool call, e.g. ``"src/foo.py"``.
    :returns: The text, or ``None`` when the file is missing, binary, too large
        to read whole, or unreadable.
    """
    from omnigent.runner.environment_filesystem import _MAX_READ_BYTES

    try:
        probe = await os_env.read(path=path, offset=1, limit=None, max_bytes=1)
        if not isinstance(probe, dict) or probe.get("encoding") != "utf-8":
            return None
        existing = await os_env.read(path=path, offset=1, limit=None, max_bytes=_MAX_READ_BYTES)
    except Exception:  # noqa: BLE001
        return None  # file does not exist yet or unreadable
    if (
        isinstance(existing, dict)
        and existing.get("encoding") == "utf-8"
        and not existing.get("truncated")
    ):
        return cast("str", existing["content"])
    return None


async def _seed_os_env_snapshot(
    os_env: OSEnvironment,
    path: str,
    filesystem_registry: FilesystemRegistry,
    conversation_id: str,
) -> None:
    """Seed the diff snapshot with *path*'s current content before a write or edit.

    Reads the file via *os_env* and passes the content to
    :meth:`~omnigent.runtime.filesystem_registry.FilesystemRegistry.seed_snapshot`
    so the before/after diff endpoint can show the original content.
    A file without complete text (see :func:`_read_os_env_text`) seeds no
    snapshot and an unknown original, since a partial or binary original
    cannot tell when a write restores it.

    :param os_env: The :class:`~omnigent.inner.os_env.OSEnvironment` used for
        the current tool dispatch — reused to avoid opening a second connection.
    :param path: Path argument forwarded from the tool call, e.g. ``"src/foo.py"``.
    :param filesystem_registry: Registry that stores the snapshot.
    :param conversation_id: Session scope for the snapshot, e.g. ``"conv_abc123"``.
    """
    original = await _read_os_env_text(os_env, path)
    filesystem_registry.seed_snapshot(path, original, session_id=conversation_id)


async def _execute_os_env_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    runner_workspace: Path | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    bundle_dir: Path | None = None,
    effective_harness: str | None = None,
) -> str:
    """
    Execute sys_os_* through a runner-local OSEnvironment.

    :param tool_name: Built-in OS tool name, e.g. ``"sys_os_read"``.
    :param args: Parsed tool-call arguments.
    :param agent_spec: Agent spec resolved for the current turn, or
        ``None`` when unavailable.
    :param conversation_id: Conversation id used for the fallback
        workspace, e.g. ``"conv_123"``.
    :param runner_workspace: Optional CLI launch workspace used for
        placeholder cwd values in remote app sessions.
    :param bundle_dir: Extracted bundle workdir from resolved spec provenance.
    :param effective_harness: Session harness override, ahead of the spec default.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. When provided, ``sys_os_write`` and
        ``sys_os_edit`` calls record changed paths so the
        ``GET …/changes`` endpoint can surface them. ``sys_os_shell``
        is not tracked — shell side-effects cannot be attributed to a
        session.
    :param resource_registry: Owner of the session's reusable environment.
        Supported Linux shells own separate request lifetimes; other shells
        use disposable helpers. Scratch calls retain their private workspace
        until shell retirement. Without a registry each call owns its helper.
    :returns: Serialized tool result string.
    """
    from omnigent.inner.os_env import (
        _DEFAULT_READ_LIMIT,
        create_os_environment,
        validate_shell_arguments,
    )

    os_env = None
    owns_environment = True
    tool_lease: ToolEnvironmentLease | None = None
    isolated_shell = False
    completed = False
    try:
        if agent_spec is None and canonicalize_harness(effective_harness) == "claude-sdk":
            raise ValueError(
                "Claude SDK callbacks require an agent spec to resolve "
                "sandbox and credential policy"
            )
        effective_spec = _effective_runner_os_env_spec(
            agent_spec, conversation_id, runner_workspace
        )
        if tool_name == SysOsShellTool.name() and effective_spec.type == "caller_process":
            invalid = validate_shell_arguments(
                args.get("command", ""), cast("int | None", args.get("timeout"))
            )
            if invalid is not None:
                return json_dumps_transport_safe(invalid)
        model_access = None
        if (
            agent_spec is not None
            and _effective_harness_name(agent_spec, effective_harness) == "claude-sdk"
            and (effective_spec.sandbox is None or effective_spec.sandbox.type != "none")
        ):
            from omnigent.runtime.workflow import claude_terminal_model_access

            model_access = await asyncio.to_thread(
                claude_terminal_model_access,
                agent_spec,
                bundle_dir=bundle_dir,
                effective_harness=effective_harness,
                cwd=effective_spec.cwd or os.getcwd(),
            )
            if model_access is None:
                raise ValueError(
                    "Claude SDK callbacks require a model credential isolation policy"
                )
        needs_shared_environment = effective_spec.sandbox is not None and any(
            p.copy_on_write for p in effective_spec.sandbox.write_path_specs
        )
        if needs_shared_environment:
            if resource_registry is None or conversation_id is None:
                raise ValueError("copy_on_write tools require a session resource registry")
            from omnigent.entities import DEFAULT_ENVIRONMENT_ID

            os_env = resource_registry.resolve_environment(
                conversation_id, DEFAULT_ENVIRONMENT_ID, agent_spec
            )
            owns_environment = False
        else:
            if (
                resource_registry is not None
                and conversation_id is not None
                and not effective_spec.fork
                and (
                    effective_spec.sandbox is None
                    or effective_spec.sandbox.credential_proxy is None
                )
            ):
                if tool_name == SysOsShellTool.name() and not effective_spec.start_in_scratch:
                    tool_lease = await resource_registry.lease_tool_environment(
                        conversation_id, effective_spec, for_shell=True
                    )
                    isolated_shell = tool_lease is not None
                else:
                    tool_lease = await resource_registry.lease_tool_environment(
                        conversation_id, effective_spec
                    )
            if tool_lease is not None:
                os_env = tool_lease.environment
                owns_environment = False
            else:
                additional_read_roots = (
                    [resource_registry.codex_skills_dir(conversation_id)]
                    if resource_registry is not None and conversation_id is not None
                    else []
                )
                construction = asyncio.create_task(
                    asyncio.to_thread(
                        create_os_environment,
                        effective_spec,
                        additional_read_roots=additional_read_roots,
                        model_access=model_access,
                        disposable_shell=tool_name == SysOsShellTool.name(),
                    )
                )
                try:
                    os_env = await asyncio.shield(construction)
                except BaseException:
                    # A cancelled callback still owns a helper created by its worker.
                    with contextlib.suppress(BaseException):
                        await await_cleanup_task(construction)
                    if (
                        construction.done()
                        and not construction.cancelled()
                        and construction.exception() is None
                    ):
                        late_environment = construction.result()
                        if late_environment is not None:
                            try:
                                await run_sync_cleanup(
                                    late_environment.close,
                                    component="runner_os_env_tool",
                                    session_id=conversation_id,
                                )
                            except asyncio.CancelledError:
                                pass
                            except Exception as cleanup_error:  # noqa: BLE001
                                _logger.warning(
                                    "Late runner OSEnvironment cleanup failed",
                                    extra={"error_type": type(cleanup_error).__name__},
                                )
                    raise
        if os_env is None:
            return "Error: unable to create OSEnvironment"
        if model_access is not None and not owns_environment:
            await asyncio.to_thread(os_env.isolate_model_credentials, model_access)

        if tool_name == SysOsReadTool.name():
            result = await os_env.read(
                path=cast("str", args.get("path", "")),
                offset=cast("int", args.get("offset", 1)),
                # Unspecified limit → agent-tool default (2 000 lines).
                # None is now "unlimited" in _read_impl, so we must be explicit.
                # Use is-None check (not `or`) so that invalid values like 0 are
                # forwarded to os_env.read for validation rather than silently
                # replaced with the default.
                limit=cast(
                    "int | None",
                    lv if (lv := args.get("limit")) is not None else _DEFAULT_READ_LIMIT,
                ),
            )
        elif tool_name == SysOsWriteTool.name():
            _path = cast("str", args.get("path", ""))
            if filesystem_registry is not None and conversation_id is not None:
                await _seed_os_env_snapshot(os_env, _path, filesystem_registry, conversation_id)
            result = await os_env.write(
                path=_path,
                content=cast("str", args.get("content", "")),
            )
            if filesystem_registry is not None and conversation_id is not None:
                # _write_impl returns {"created": True} when the file did not
                # previously exist, {"created": False} for an overwrite.
                was_created = isinstance(result, dict) and result.get("created") is True
                status = "created" if was_created else "modified"
                await filesystem_registry.record_tracked_change(
                    _path, status, conversation_id, lambda: _read_os_env_text(os_env, _path)
                )
        elif tool_name == SysOsEditTool.name():
            _path = cast("str", args.get("path", ""))
            if filesystem_registry is not None and conversation_id is not None:
                await _seed_os_env_snapshot(os_env, _path, filesystem_registry, conversation_id)
            result = await os_env.edit(
                path=_path,
                old_text=cast("str | None", args.get("oldText") or args.get("old_string")),
                new_text=cast("str | None", args.get("newText") or args.get("new_string")),
                edits=cast("list[dict[str, str]] | None", args.get("edits")),
            )
            if filesystem_registry is not None and conversation_id is not None:
                await filesystem_registry.record_tracked_change(
                    _path, "modified", conversation_id, lambda: _read_os_env_text(os_env, _path)
                )
        elif tool_name == SysOsShellTool.name():
            if isolated_shell:
                assert tool_lease is not None and tool_lease.shell_launcher is not None
                result = await os_env.isolated_shell(
                    command=cast("str", args.get("command", "")),
                    timeout=cast("int | None", args.get("timeout")),
                    launcher=tool_lease.shell_launcher,
                )
            else:
                result = await os_env.shell(
                    command=cast("str", args.get("command", "")),
                    timeout=cast("int | None", args.get("timeout")),
                )
        else:
            return f"Error: {tool_name} not implemented"
        # Isolated requests publish an exit status only after their owned lifetimes retire.
        command_exited = (
            isolated_shell
            and isinstance(result, dict)
            and type(result.get("exit_code")) is int
            and result.get("exit_code") != 0
        )
        completed = (tool_name != SysOsShellTool.name() or isolated_shell) and not (
            isinstance(result, dict)
            and (("error" in result and not command_exited) or result.get("timed_out"))
        )
    except Exception as exc:
        _logger.exception(
            "runner OSEnvironment dispatch failed for %s",
            tool_name,
            extra={"session_id": conversation_id},
        )
        return json_dumps_transport_safe({"error": str(exc)})
    finally:
        if tool_lease is not None:
            await tool_lease.release(reusable=completed)
        elif os_env is not None and owns_environment:
            await run_sync_cleanup(
                os_env.close,
                component="runner_os_env_tool",
                session_id=conversation_id,
            )

    return json_dumps_transport_safe(result)


# ── REST-backed tools (Phase 1) ──────────────────────────


async def _execute_rest_tool(
    tool_name: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient | None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
) -> str:
    """Execute a REST-backed tool by calling server APIs.

    Uses the ``/v1/sessions`` API: creates a child session,
    posts a message event to kick off the turn, and returns the
    session_id as the handle. Cancellation sends an interrupt
    event to the child session.

    :param tool_name: The tool to execute, e.g.
        ``"sys_call_async"``.
    :param args: Tool arguments from the LLM.
    :param server_client: httpx client pointed at the Omnigent server.
    :param agent_id: Durable agent id, e.g. ``"ag_abc123"``.
        Required from the session context.
    :param conversation_id: Parent conversation id, e.g.
        ``"conv_abc123"``. Used to look up the runner binding
        on the parent session so the child session can be bound
        to the same runner.
    :returns: JSON result string for the LLM.
    """
    if server_client is None:
        return f"Error: {tool_name} requires server access"

    if tool_name == SysCallAsyncTool.name():
        # agent_id must be provided by the session context.
        resolved_agent_id = agent_id
        if resolved_agent_id is None:
            return "Error: sys_call_async requires agent_id from the session context"

        input_items = args.get("input") or [{"role": "user", "content": args.get("prompt", "")}]
        try:
            # Create a child session bound to the same agent.
            create_resp = await server_client.post(
                "/v1/sessions",
                json={"agent_id": resolved_agent_id},
                timeout=30.0,
            )
            if create_resp.status_code not in (200, 201):
                return (
                    f"Error: sys_call_async session create returned "
                    f"{create_resp.status_code}: {create_resp.text[:200]}"
                )
            session_id = create_resp.json()["id"]

            # Bind to the parent's runner so event forwarding works.
            if conversation_id is not None:
                try:
                    parent_resp = await _get_session_metadata(
                        server_client, conversation_id, timeout=10.0
                    )
                    if parent_resp.status_code == 200:
                        parent_runner = parent_resp.json().get("runner_id")
                        if parent_runner:
                            await server_client.patch(
                                f"{_session_url(session_id)}",
                                json={"runner_id": parent_runner},
                                timeout=10.0,
                            )
                except (httpx.HTTPError, ValueError):
                    _logger.debug(
                        "sys_call_async: failed to bind runner for child session %s",
                        session_id,
                        exc_info=True,
                    )

            # Post the message event to start the turn.
            content = input_items
            if isinstance(content, str):
                content = [{"type": "input_text", "text": content}]
            event_body: _JsonObject = {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": content,
                },
            }
            event_resp = await server_client.post(
                f"{_session_url(session_id)}/events",
                json=event_body,
                timeout=30.0,
            )
            if event_resp.status_code >= 400:
                return (
                    f"Error: sys_call_async event post returned "
                    f"{event_resp.status_code}: {event_resp.text[:200]}"
                )
            return json.dumps(
                {
                    "handle_id": session_id,
                    # Compatibility alias for older clients; remove in 0.8.0.
                    "task_id": session_id,
                    "status": "running",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_call_async failed: {exc}"

    if tool_name == SysCancelAsyncTool.name():
        # ``task_id`` fallback supports older clients; remove in 0.8.0.
        handle_id = args.get("handle_id") or args.get("task_id", "")
        try:
            resp = await server_client.post(
                f"{_session_url(handle_id)}/events",
                json={"type": "interrupt", "data": {}},
                timeout=30.0,
            )
            if resp.status_code in (200, 201, 202):
                return f"Cancelled async handle {handle_id}"
            return f"Error: sys_cancel_async returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_cancel_async failed: {exc}"

    return f"Error: {tool_name} not implemented in REST dispatch"


# ── File tools (Phase 1) ──────────────────────────────────


def _session_upload_roots(
    agent_spec: AgentSpec | None,
    conversation_id: str,
    *,
    runner_workspace: Path | None,
    session_workspace: Path | UnknownSessionWorkspace | None,
    resource_registry: SessionResourceRegistry | None,
) -> list[Path]:
    """
    Return the directories ``sys_files_upload`` may read from, searched in order.

    The session's own workspace wins: its native terminal and tools run there.
    Otherwise use the session's default environment root, the one its filesystem
    routes serve; a runner that isolates sessions gives each session its own
    subdirectory there, never the shared runner workspace. When neither the
    session nor the runner has a workspace, the agent's tools use a separate
    per-session directory, so it is searched first.

    :param agent_spec: The session's agent spec, or ``None`` when unresolved.
    :param conversation_id: The session id, e.g. ``"conv_abc123"``.
    :param runner_workspace: The runtime cwd: the session's workspace, else the
        runner's, e.g. ``Path("/repo")``; ``None`` when neither has one.
    :param session_workspace: The session's server-stored workspace, e.g.
        ``Path("/repo")``; ``None`` when it has none, or
        :data:`UNKNOWN_SESSION_WORKSPACE` when it could not be read, which no
        fallback root may stand in for.
    :param resource_registry: The runner's session resource registry.
    :returns: The upload roots; empty when no boundary can be established.
    """
    if isinstance(session_workspace, UnknownSessionWorkspace):
        return []
    if session_workspace is not None:
        return [session_workspace]
    roots: list[Path] = []
    if runner_workspace is None:
        tools_cwd = _effective_runner_os_env_spec(agent_spec, conversation_id).cwd
        assert tools_cwd is not None
        roots.append(Path(tools_cwd))
    if resource_registry is not None:
        # Without an os_env the registry reports no filesystem; use its spec-less default.
        spec = agent_spec if getattr(agent_spec, "os_env", None) is not None else None
        default_root = resource_registry.compute_default_env_root(conversation_id, spec)
        if default_root is not None and Path(default_root) not in roots:
            roots.append(Path(default_root))
    return roots


def _resolve_upload_path(path: str, roots: list[Path]) -> tuple[Path, Path]:
    """
    Resolve *path* within the first upload root that holds it as a file.

    :param path: The agent-supplied path, e.g. ``"out/report.md"``.
    :param roots: Upload roots from :func:`_session_upload_roots`, non-empty.
    :returns: The file and its upload root; when no root holds it, the first
        in-bounds candidate, so reading it reports the missing file.
    :raises ValueError: If *path* escapes every root.
    """
    candidates: list[tuple[Path, Path]] = []
    first_escape: ValueError | None = None
    for root in roots:
        try:
            candidates.append((safe_resolve(path, root), root))
        except ValueError as exc:
            first_escape = first_escape or exc
    for candidate, root in candidates:
        if candidate.is_file():
            return candidate, root
    if candidates:
        return candidates[0]
    assert first_escape is not None
    raise first_escape


async def _execute_file_tool(
    tool_name: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient | None,
    *,
    conversation_id: str | None,
    agent_spec: AgentSpec | None = None,
    runner_workspace: Path | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    resource_registry: SessionResourceRegistry | None = None,
) -> str:
    """
    Execute a file tool by calling session-scoped server file APIs.

    :param tool_name: File tool name, e.g. ``"sys_files_upload"``.
    :param args: Parsed tool arguments.
    :param server_client: HTTP client for the Omnigent server.
    :param conversation_id: Owning session/conversation id,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Agent spec resolved for the current turn.
    :param runner_workspace: The runtime cwd, e.g. ``Path("/repo")``, or ``None``.
    :param session_workspace: The session's server-stored workspace, e.g.
        ``Path("/repo")``, ``None`` or :data:`UNKNOWN_SESSION_WORKSPACE`. See
        :func:`_session_upload_roots`.
    :param resource_registry: The runner's session resource registry, which
        knows the session's default environment root.
    :returns: Tool result string.
    """
    if server_client is None:
        return f"Error: {tool_name} requires server access"
    if conversation_id is None:
        return f"Error: {tool_name} requires a session id"
    files_path = f"{_session_url(conversation_id)}/resources/files"

    if tool_name == UploadFileTool.name():
        from omnigent.mcp_selection import FACTORY_MCP_SERVICE
        from omnigent.runner.github_images import _sniff
        from omnigent.runtime.content_resolver import MAX_ATTACHMENT_UPLOAD_BYTES

        factory_upload = any(key in args for key in ("factory_project_id", "factory_ticket_id"))
        if not factory_upload and agent_spec is not None and not agent_spec.tool_groups.files:
            return "Error: A Factory destination is required; session uploads are disabled"
        if factory_upload:
            if not all(args.get(key) for key in ("factory_project_id", "factory_ticket_id")):
                return "Error: factory_project_id and factory_ticket_id must be provided together"
            if agent_spec is None or not any(
                server.name == FACTORY_MCP_SERVICE and server.transport == "registry"
                for server in agent_spec.mcp_servers
            ):
                return (
                    "Error: Factory ticket attachments require this session's "
                    "Factory tool selection"
                )
            try:
                project = _route_identifier(args["factory_project_id"], "Project")
                ticket = _route_identifier(args["factory_ticket_id"], "Ticket")
            except ValueError as exc:
                return f"Error: {exc}"
            files_path = f"/v1/projects/{project}/tickets/{ticket}/attachments"
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return "Error: sys_files_upload failed: empty path"
        # The read runs in the un-sandboxed runner, so the path must stay inside this
        # session's workspace, or an agent could upload host or sibling-session files.
        roots = _session_upload_roots(
            agent_spec,
            conversation_id,
            runner_workspace=runner_workspace,
            session_workspace=session_workspace,
            resource_registry=resource_registry,
        )
        if not roots:
            return "Error: sys_files_upload failed: the session workspace is unknown"
        try:
            resolved, workspace = _resolve_upload_path(path, roots)
        except ValueError as exc:
            return f"Error: sys_files_upload failed: {exc}"
        filename = resolved.name
        try:
            with safe_open(resolved, workspace) as f:
                content = f.read(MAX_ATTACHMENT_UPLOAD_BYTES + 1) if factory_upload else f.read()
            if factory_upload and len(content) > MAX_ATTACHMENT_UPLOAD_BYTES:
                return (
                    "Error: Attachment exceeds the "
                    f"{MAX_ATTACHMENT_UPLOAD_BYTES // (1024 * 1024)} MB limit"
                )
            guessed_type = mimetypes.guess_type(filename)[0] or ""
            image_upload = factory_upload and (
                _sniff(content) is not None or guessed_type.startswith("image/")
            )
            if image_upload:
                files_path += "/images/v1"
            resp = await server_client.post(
                files_path,
                files={"file": (filename, content)},
                data={"image_only": "true"} if image_upload else None,
                headers={ORCHESTRATION_SOURCE_HEADER: conversation_id} if factory_upload else None,
                timeout=60.0,
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                if factory_upload:
                    label = re.sub(r"[\\\[\]\r\n]", " ", data["filename"])
                    label = re.sub(r"([`*_<>~|#&])", r"\\\1", label).strip() or "Attachment"
                    return json.dumps(
                        {
                            "file_id": data["id"],
                            "url": data["url"],
                            "markdown": f"{'!' if image_upload else ''}[{label}]({data['url']})",
                        }
                    )
                return json.dumps({"file_id": data.get("id"), "filename": filename})
            if factory_upload:
                if resp.status_code == 404:
                    upload_kind = "image uploads" if image_upload else "attachments"
                    return (
                        f"Error: Server does not support agent {upload_kind}, "
                        "or the Factory ticket is unavailable (404)"
                    )
                return f"Error: Factory attachment upload returned {resp.status_code}: {resp.text}"
            return f"Error: upload returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_files_upload failed: {exc}"

    if tool_name == DownloadFileTool.name():
        file_id = args.get("file_id", "")
        try:
            resp = await server_client.get(
                f"{files_path}/{_route_identifier(file_id, 'File')}/content",
                timeout=30.0,
            )
            if resp.status_code == 200:
                return resp.text
            return f"Error: download returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: {DownloadFileTool.name()} failed: {exc}"

    if tool_name == ListFilesTool.name():
        try:
            resp = await server_client.get(files_path, timeout=30.0)
            if resp.status_code == 200:
                return json.dumps(resp.json())
            return f"Error: {tool_name} returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: {tool_name} failed: {exc}"

    return f"Error: {tool_name} not implemented in file dispatch"


# ── Terminal tools (Phase 2) ──────────────────────────────


async def _execute_terminal_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    runner_workspace: Path | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
) -> str:
    """Execute a terminal tool using the runner's TerminalRegistry.

    :param runner_workspace: Optional CLI launch workspace passed
        into ``ToolContext.workspace`` for terminal cwd resolution.
    :param session_inbox: Per-session queue drained by
        ``sys_read_inbox``. Accepted at the dispatcher boundary but
        no longer threaded into the launch tool — kept for callers
        that still pass it.
    :param publish_event: Per-session SSE emitter (the runner's
        ``_publish_event``). When set, a fresh ``sys_terminal_launch``
        emits ``session.resource.created`` and a successful
        ``sys_terminal_close`` emits ``session.resource.deleted`` so
        the web rail updates mid-turn instead of waiting for the
        response-end terminals-cache invalidation. ``None`` for
        in-process callers / tests that don't relay.
    :param resource_registry: Optional session-resource registry used to
        observe fresh launches as auxiliary terminal resources.
    """
    import asyncio

    if terminal_registry is None:
        return "Error: terminal_registry not available in runner"
    if agent_spec is None:
        return "Error: agent_spec not available for terminal dispatch"
    if conversation_id is None:
        return "Error: conversation_id required for terminal tools"

    from omnigent.tools.base import ToolContext

    ctx = ToolContext(
        task_id=task_id or "unknown",
        agent_id=agent_id or "unknown",
        workspace=runner_workspace,
        conversation_id=conversation_id,
    )

    del session_inbox
    if tool_name == SysTerminalLaunchTool.name():
        tool_instance: Tool = SysTerminalLaunchTool(
            spec=agent_spec,
            registry=terminal_registry,
        )
    elif tool_name == SysTerminalSendTool.name():
        tool_instance = SysTerminalSendTool(registry=terminal_registry)
    elif tool_name == SysTerminalReadTool.name():
        tool_instance = SysTerminalReadTool(registry=terminal_registry)
    elif tool_name == SysTerminalListTool.name():
        tool_instance = SysTerminalListTool(registry=terminal_registry)
    elif tool_name == SysTerminalCloseTool.name():
        tool_instance = SysTerminalCloseTool(registry=terminal_registry)
    else:
        return f"Error: unknown terminal tool {tool_name}"

    arguments_str = json.dumps(args)

    # Terminal tools use blocking tmux APIs; bridge via to_thread.
    try:
        output = await asyncio.to_thread(tool_instance.invoke, arguments_str, ctx)
    except Exception as exc:  # noqa: BLE001
        return f"Error: {tool_name} failed: {type(exc).__name__}: {exc}"

    # Surface the resource lifecycle on the live SSE stream. The
    # tool ran in the runner process, where ``session_stream`` (the
    # AP-server pub-sub the web UI subscribes to) has no subscribers;
    # ``publish_event`` is the runner's own per-session queue, which
    # the Omnigent server's relay republishes onto ``session_stream``.
    if publish_event is not None and tool_name in (
        SysTerminalLaunchTool.name(),
        SysTerminalCloseTool.name(),
    ):
        await _emit_terminal_resource_event(
            tool_name=tool_name,
            output=output,
            args=args,
            conversation_id=conversation_id,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            publish_event=publish_event,
        )
    return output


async def _emit_terminal_resource_event(
    *,
    tool_name: str,
    output: str,
    args: _JsonObject,
    conversation_id: str,
    terminal_registry: TerminalRegistry,
    resource_registry: SessionResourceRegistry | None,
    publish_event: Callable[[str, _JsonObject], None],
) -> None:
    """Emit a ``session.resource.{created,deleted}`` event for a terminal tool.

    Parses the terminal tool's JSON envelope and pushes a matching
    SSE event onto ``publish_event`` so live subscribers (the web
    rail) see tool-launched / tool-closed terminals immediately. The
    event shapes match the REST resource path
    (:func:`omnigent.server.routes.sessions._publish_and_persist_resource_event`)
    so the AP-server relay and the web UI handle both surfaces
    identically.

    Best-effort: a malformed / error envelope, an unexpected status,
    or a registry miss is a silent no-op — the snapshot endpoint
    (``GET /resources/terminals``) plus the response-end cache
    invalidation remain the source of truth for reconnecting clients.

    :param tool_name: The terminal tool name, e.g.
        ``"sys_terminal_launch"`` or ``"sys_terminal_close"``.
    :param output: The tool's JSON-encoded result envelope, e.g.
        ``{"terminal": "bash", "session": "s1", "status": "launched"}``.
    :param args: Parsed launch / close arguments — fallback source
        for ``terminal`` / ``session`` if the envelope omits them.
    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_registry: The runner's ``TerminalRegistry``,
        used to look up the live instance for a fresh launch.
    :param resource_registry: Optional session-resource registry used to
        observe fresh launches as auxiliary terminal resources.
    :param publish_event: The runner's per-session SSE emitter.
    """
    try:
        envelope = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(envelope, dict):
        return
    terminal_name = envelope.get("terminal") or args.get("terminal")
    session_key = envelope.get("session") or args.get("session")
    if not isinstance(terminal_name, str) or not isinstance(session_key, str):
        return

    status = envelope.get("status")
    if tool_name == SysTerminalLaunchTool.name() and status == "launched":
        await _publish_terminal_created_event(
            conversation_id=conversation_id,
            terminal_name=terminal_name,
            session_key=session_key,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            publish_event=publish_event,
        )
    elif tool_name == SysTerminalCloseTool.name() and status == "closed":
        _publish_terminal_deleted_event(
            conversation_id=conversation_id,
            terminal_name=terminal_name,
            session_key=session_key,
            publish_event=publish_event,
        )


async def _publish_terminal_created_event(
    *,
    conversation_id: str,
    terminal_name: str,
    session_key: str,
    terminal_registry: TerminalRegistry,
    resource_registry: SessionResourceRegistry | None,
    publish_event: Callable[[str, _JsonObject], None],
) -> None:
    """Build and publish ``session.resource.created`` for a fresh launch.

    Looks up the live :class:`TerminalInstance` from the registry and
    projects it through :func:`terminal_resource_view` so the wire
    shape exactly matches the REST resource path. A registry miss
    (the instance vanished between launch and lookup) is a silent
    no-op.

    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_name: Terminal spec name, e.g. ``"bash"``.
    :param session_key: Per-launch session key, e.g. ``"s1"``.
    :param terminal_registry: The runner's ``TerminalRegistry``.
    :param resource_registry: Optional session-resource registry used to
        observe the launched terminal as auxiliary.
    :param publish_event: The runner's per-session SSE emitter.
    """
    from omnigent.entities.session_resources import session_resource_view_to_dict

    instance = terminal_registry.get(conversation_id, terminal_name, session_key)
    if instance is None:
        return
    if resource_registry is not None:
        try:
            view = await resource_registry.observe_auxiliary_terminal(
                conversation_id,
                terminal_name,
                session_key,
                instance,
            )
        except Exception:
            _logger.exception(
                "Failed to observe tool-launched terminal: session=%s terminal=%s:%s",
                conversation_id,
                terminal_name,
                session_key,
                extra={"session_id": conversation_id},
            )
            return
        resource = session_resource_view_to_dict(view)
    else:
        from omnigent.entities.session_resources import terminal_resource_view
        from omnigent.terminals.registry import TerminalListEntry

        entry = TerminalListEntry(
            terminal_name=terminal_name,
            session_key=session_key,
            instance=instance,
        )
        resource = session_resource_view_to_dict(terminal_resource_view(conversation_id, entry))
    publish_event(
        conversation_id,
        {"type": "session.resource.created", "resource": resource},
    )

    # Legacy fallback for callers that do not have a SessionResourceRegistry:
    # start the runner-side pane-activity watcher here so the web "active"
    # badge still works. Normal runner dispatch uses observe_auxiliary_terminal
    # above, which owns the watcher and terminal-exit lifecycle semantics.
    if resource_registry is not None:
        return
    resource_id = resource["id"]
    if isinstance(resource_id, str) and resource_id:
        loop = asyncio.get_running_loop()

        def _on_activity() -> None:
            event: _JsonObject = {
                "type": "session.terminal.activity",
                "session_id": conversation_id,
                "terminal_id": resource_id,
            }
            loop.call_soon_threadsafe(
                publish_event,
                conversation_id,
                event,
            )

        instance.start_idle_watcher_thread(on_activity=_on_activity)


def _publish_terminal_deleted_event(
    *,
    conversation_id: str,
    terminal_name: str,
    session_key: str,
    publish_event: Callable[[str, _JsonObject], None],
) -> None:
    """Build and publish ``session.resource.deleted`` for a closed terminal.

    The delete event carries only the deterministic resource id (no
    instance lookup needed), matching the shape the REST resource
    path emits via ``_publish_and_persist_resource_event``.

    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_name: Terminal spec name, e.g. ``"bash"``.
    :param session_key: Per-launch session key, e.g. ``"s1"``.
    :param publish_event: The runner's per-session SSE emitter.
    """
    from omnigent.entities.session_resources import terminal_resource_id

    publish_event(
        conversation_id,
        {
            "type": "session.resource.deleted",
            "resource_id": terminal_resource_id(terminal_name, session_key),
            "resource_type": "terminal",
            "session_id": conversation_id,
        },
    )


# ── Async inbox tools (Step 7) ───────────────────────────


async def _execute_async_inbox_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    session_inbox: asyncio.Queue[_JsonObject] | None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    server_client: httpx.AsyncClient | None,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    agent_name: str | None,
    runner_workspace: Path | None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None,
    mcp_manager: RunnerMcpManager | None,
    filesystem_registry: FilesystemRegistry | None = None,
    harness_client: httpx.AsyncClient | None = None,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    caller_user_id: str | None = None,
) -> str:
    """
    Runner-local dispatch for async inbox tools.

    Backed by per-session ``asyncio.Queue`` (SESSION_REARCHITECTURE
    Step 7).

    :param tool_name: Tool name, e.g. ``"sys_read_inbox"``.
    :param args: Parsed JSON arguments from the LLM.
    :param session_inbox: Per-session completion queue.
    :param session_async_tasks: Per-session handle_id →
        ``(Task, cancel_event)`` tuple map.
    :param filesystem_registry: Optional registry for tracking file
        changes made by tools spawned via ``sys_call_async``.
        Forwarded to ``_spawn_async_tool`` so that async OS-env tool
        calls record paths for the ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used by
        async terminal-tool launches.
    :param harness_client: Unused; kept for caller compatibility.
    :param effective_harness: Harness the session actually runs, forwarded to
        ``_spawn_async_tool`` so the target is judged against the surface the
        session was advertised.
    :param wake_on_async_result: Forwarded to ``_spawn_async_tool``.
    :param session_workspace: The session's own workspace, forwarded to
        ``_spawn_async_tool`` for file tools.
    :returns: Tool output string.
    """
    del harness_client
    if tool_name == SysReadInboxTool.name():
        return await _drain_inbox(
            session_inbox,
            server_client=server_client,
            conversation_id=conversation_id,
        )

    if tool_name == SysCallAsyncTool.name():
        # the task's result wake names the actor of
        # the turn dispatching it, resolved now, while that turn is running. A dispatch the
        # actor can't be resolved for is refused before a handle promises a wake.
        dispatch_actor: str | None = None
        if deferred_wake_actor_enabled():
            try:
                dispatch_actor = await _deferred_wake_actor(
                    caller_user_id=caller_user_id,
                    server_client=server_client,
                    conversation_id=conversation_id,
                )
            except DeferredWakeActorUnavailable as exc:
                target = args.get("tool")
                _logger.warning(
                    "sys_call_async refused for %s in session=%s: %s",
                    target,
                    conversation_id,
                    exc,
                    extra={"session_id": conversation_id},
                )
                return f"Error: sys_call_async did not start {target}: {exc}."
        return _spawn_async_tool(
            args,
            session_inbox=session_inbox,
            session_async_tasks=session_async_tasks,
            server_client=server_client,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            agent_spec=agent_spec,
            conversation_id=conversation_id,
            task_id=task_id,
            agent_id=agent_id,
            agent_name=agent_name,
            runner_workspace=runner_workspace,
            local_tool_workdir=local_tool_workdir,
            mcp_manager=mcp_manager,
            filesystem_registry=filesystem_registry,
            effective_harness=effective_harness,
            wake_on_async_result=wake_on_async_result,
            session_workspace=session_workspace,
            dispatch_actor=dispatch_actor,
        )

    if tool_name == SysCancelAsyncTool.name():
        return _cancel_async_tool(
            args,
            session_async_tasks=session_async_tasks,
        )

    return f"Error: {tool_name} not implemented in async inbox dispatch"


def _format_terminal_idle_item(
    payload: _JsonObject,
) -> str:
    """
    Render a terminal-idle inbox item for ``sys_read_inbox``.

    :param payload: Canonical terminal-idle inbox payload.
    :returns: Human-readable inbox line.
    :raises ValueError: If the payload is missing required fields or
        top-level and content identities disagree.
    """
    payload_type = payload.get("type")
    source = payload.get("source")
    session = payload.get("session")
    content = payload.get("content")
    if payload_type != "terminal_idle":
        raise ValueError("terminal-idle inbox payload must have type 'terminal_idle'")
    if not isinstance(source, str) or not source:
        raise ValueError("terminal-idle inbox payload requires non-empty string source")
    if not isinstance(session, str) or not session:
        raise ValueError("terminal-idle inbox payload requires non-empty string session")
    if not isinstance(content, dict):
        raise ValueError("terminal-idle inbox payload requires object content")
    if content.get("status") != "idle":
        raise ValueError("terminal-idle inbox payload content.status must be 'idle'")
    if content.get("terminal") != source or content.get("session") != session:
        raise ValueError(
            "terminal-idle inbox payload content terminal/session must match source/session"
        )
    return f"[System: inbox item terminal_idle — terminal {source}:{session} is idle]"


def _truncate_inbox_output(output: object, *, source_session_id: str | None = None) -> str:
    """
    Convert an inbox payload output to bounded text.

    Delivery stays capped to bound the wake prompt; when the payload
    came from a session whose transcript persists the full text, the
    truncation marker names the retrieval path so the recipient can
    read the rest instead of losing it.

    :param output: Raw payload output, e.g. ``"done"`` or an error
        object converted by the caller.
    :param source_session_id: Session whose transcript holds the full
        text (e.g. a completed sub-agent), or ``None`` when there is
        no session to read back.
    :returns: Text capped for LLM delivery.
    """
    text = output if isinstance(output, str) else str(output)
    if len(text) <= _INBOX_OUTPUT_MAX_CHARS:
        return text
    hint = (
        f" — read the full text with sys_session_get_history "
        f"conversation_id={source_session_id} tail_items=1 "
        f"content_max_chars={min(len(text), _HISTORY_MAX_TOTAL_CHARS)}"
        if source_session_id
        else ""
    )
    return (
        text[:_INBOX_OUTPUT_MAX_CHARS].rstrip()
        + f"\n...[truncated {len(text) - _INBOX_OUTPUT_MAX_CHARS} chars{hint}]"
    )


def _format_async_task_item(payload: _JsonObject) -> str:
    """
    Render a completed/failed/cancelled async-task inbox payload.

    :param payload: Async-task payload with ``handle_id``,
        ``tool_name``, ``status``, ``output`` keys.
    :returns: Human-readable inbox line.
    """
    handle_id = payload.get("handle_id", "unknown")
    tool = payload.get("tool_name", "unknown")
    status = payload.get("status", "unknown")
    # A sub-agent's full result persists in its own session transcript,
    # so a truncated delivery can point the parent at the retrieval path.
    retrieval_id = _subagent_child_id(payload) if payload.get("type") == "sub_agent" else None
    output = _truncate_inbox_output(payload.get("output", ""), source_session_id=retrieval_id)
    # An empty completion (e.g. a native child that idled with no assistant
    # text — the runner delivers "" rather than fabricating from stale
    # history) must read as "produced no output", not a dangling
    # "…returned: " that the parent LLM mistakes for a truncated handoff.
    has_output = bool(output and output.strip())
    if payload.get("type") == "sub_agent":
        agent = payload.get("agent") or payload.get("tool_name", "sub_agent")
        title = payload.get("title", "")
        target = f"{agent}:{title}" if title else str(agent)
        if status == "completed":
            # A confirmed completion can overturn an optimistic cancellation the
            # parent was already told about; note the correction so the earlier
            # cancelled line is not read as a contradiction.
            corrected = (
                ", superseding its earlier cancelled notice"
                if payload.get("corrected_status") == "cancelled"
                else ""
            )
            if not has_output:
                return (
                    f"[System: sub-agent task {handle_id} completed — {target} "
                    f"produced no output{corrected}]"
                )
            return (
                f"[System: sub-agent task {handle_id} completed — {target} "
                f"returned: {output}{corrected}]"
            )
        if status == "failed":
            return f"[System: sub-agent task {handle_id} failed — {target} error: {output}]"
        if status == "cancelled":
            if not has_output:
                return f"[System: sub-agent task {handle_id} cancelled — {target}]"
            # A cancelled turn may still have produced real output (the agent
            # kept working after the interrupt); surface it instead of
            # silently dropping the result.
            return (
                f"[System: sub-agent task {handle_id} cancelled — {target}; "
                f"output before cancellation: {output}]"
            )
        return f"[System: sub-agent task {handle_id} {status} — {target}: {output}]"
    if status == "completed":
        if not has_output:
            return f"[System: task {handle_id} completed — {tool} produced no output]"
        return f"[System: task {handle_id} completed — {tool} returned: {output}]"
    if status == "failed":
        return f"[System: task {handle_id} failed — {tool} error: {output}]"
    if status == "cancelled":
        return f"[System: task {handle_id} cancelled]"
    return f"[System: task {handle_id} {status} — {tool}: {output}]"


def _subagent_child_id(payload: _JsonObject) -> str | None:
    """
    Extract the child session id from a sub-agent inbox payload.

    :param payload: Inbox payload, e.g. a ``type="sub_agent"`` item.
    :returns: Child session id, or ``None`` when absent.
    """
    for key in ("conversation_id", "task_id", "handle_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _subagent_policy_failure_payload(payload: _JsonObject) -> _JsonObject:
    """
    Return a fail-closed copy of a sub-agent inbox payload.

    :param payload: Original inbox payload.
    :returns: Payload with output replaced by a policy-failure
        sentinel.
    """
    return {**payload, "output": _SUBAGENT_POLICY_FAILURE_OUTPUT}


def _subagent_tool_result_policy_request(
    payload: _JsonObject,
    output: str,
) -> _JsonObject:
    """
    Build the Omnigent policy-evaluation request for delayed child output.

    :param payload: Completed sub-agent inbox payload.
    :param output: Raw child output text.
    :returns: JSON body for ``POST /policies/evaluate``.
    """
    return {
        "event": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": output},
            "request_data": {
                "name": "sys_session_send",
                "tool": "sys_session_send",
                "args": {
                    "agent": payload.get("agent") or payload.get("tool_name"),
                    "title": payload.get("title"),
                    "conversation_id": _subagent_child_id(payload),
                },
            },
        }
    }


async def _post_subagent_policy_verdict(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    payload: _JsonObject,
    output: str,
) -> _JsonObject | None:
    """
    POST delayed sub-agent output to Omnigent policy evaluation.

    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param payload: Completed sub-agent inbox payload.
    :param output: Raw child output text.
    :returns: Parsed policy verdict, or ``None`` on failure.
    """
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/policies/evaluate",
            json=_subagent_tool_result_policy_request(payload, output),
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError):
        _logger.exception(
            "Sub-agent inbox TOOL_RESULT policy evaluation failed for parent=%s child=%s",
            conversation_id,
            _subagent_child_id(payload),
            extra={"session_id": conversation_id},
        )
        return None
    if resp.status_code >= 400:
        _logger.warning(
            "Sub-agent inbox TOOL_RESULT policy evaluation rejected for "
            "parent=%s status=%s body=%s",
            conversation_id,
            resp.status_code,
            resp.text,
            extra={"session_id": conversation_id},
        )
        return None
    try:
        return _string_object_dict(resp.json())
    except (json.JSONDecodeError, ValueError):
        _logger.warning(
            "Sub-agent inbox TOOL_RESULT policy evaluation returned non-JSON for parent=%s",
            conversation_id,
            extra={"session_id": conversation_id},
        )
        return None


def _apply_subagent_policy_verdict(
    payload: _JsonObject,
    verdict: _JsonObject,
) -> _SubagentInboxEvaluation:
    """
    Apply an Omnigent policy verdict to a sub-agent inbox payload.

    :param payload: Original completed sub-agent payload.
    :param verdict: Parsed Omnigent policy response, e.g.
        ``{"result": "POLICY_ACTION_ALLOW"}``.
    :returns: Evaluation result for ``sys_read_inbox`` formatting.
    """
    result = verdict.get("result")
    if result in {"POLICY_ACTION_DENY", "POLICY_ACTION_ASK"}:
        reason = verdict.get("reason") or "no reason given"
        return _SubagentInboxEvaluation(
            {**payload, "output": f"[Result suppressed by policy: {reason}]"}
        )
    if result in {"POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"}:
        transformed = verdict.get("data")
        if transformed is None:
            return _SubagentInboxEvaluation(payload)
        if not isinstance(transformed, str):
            _logger.warning(
                "Sub-agent inbox TOOL_RESULT policy data must be str; got %s",
                type(transformed).__name__,
                extra={"session_id": runner_primary_session_id()},
            )
        return _SubagentInboxEvaluation(
            {
                **payload,
                "output": transformed if isinstance(transformed, str) else str(transformed),
            }
        )
    _logger.warning(
        "Sub-agent inbox TOOL_RESULT policy evaluation returned unknown result=%r",
        result,
        extra={"session_id": runner_primary_session_id()},
    )
    return _SubagentInboxEvaluation(
        _subagent_policy_failure_payload(payload),
        retry_original=True,
    )


async def _evaluate_subagent_inbox_output(
    payload: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> _SubagentInboxEvaluation:
    """
    Apply parent TOOL_RESULT policy to a delayed sub-agent payload.

    :param payload: Inbox payload for a completed sub-agent task.
    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Evaluation result carrying the safe payload plus retry
        metadata for transient evaluation failures.
    """
    if (
        payload.get("type") != "sub_agent"
        or payload.get("status") not in _SUBAGENT_POLICY_STATUSES
    ):
        return _SubagentInboxEvaluation(payload)
    output = payload.get("output")
    if not isinstance(output, str) or server_client is None or conversation_id is None:
        return _SubagentInboxEvaluation(
            _subagent_policy_failure_payload(payload),
            retry_original=True,
        )
    verdict = await _post_subagent_policy_verdict(
        server_client=server_client,
        conversation_id=conversation_id,
        payload=payload,
        output=output,
    )
    if verdict is None:
        return _SubagentInboxEvaluation(
            _subagent_policy_failure_payload(payload),
            retry_original=True,
        )
    return _apply_subagent_policy_verdict(payload, verdict)


async def _cleanup_drained_subagent_work(
    payload: _JsonObject, *, server_client: httpx.AsyncClient | None
) -> None:
    """
    Remove terminal sub-agent work after its inbox item is drained.

    Also writes the delivered-id receipt on the child session so a runner
    restart does not re-queue this turn's result. The write is best effort:
    a lost receipt costs one duplicate delivery after a restart, whereas a
    lost result would never reach the parent.

    A drained ``failed`` that is only the launch reaper's guess is not final:
    the dispatch stays registered and un-receipted so the child's own terminal
    edge can still replace it and reach the parent. Draining that genuine
    result (or session teardown) performs the cleanup instead.

    :param payload: Drained inbox payload.
    :param server_client: HTTP client pointed at the Omnigent server, or
        ``None`` when the drain runs without server access.
    :returns: None.
    """
    if payload.get("type") != "sub_agent":
        return
    if payload.get("status") not in _SUBAGENT_INBOX_TERMINAL_STATUSES:
        return
    child_id = _subagent_child_id(payload)
    if child_id is None:
        return
    work_id = payload.get("work_id")
    if not isinstance(work_id, str) or not work_id:
        return
    from omnigent.runner import subagent_work as _subagent_work

    # A refused turn's retry was never the child's dispatch: its receipt would erase one.
    if _subagent_work.forget_refused_retry(work_id, payload.get("status")):
        return
    entry = _subagent_work.get_subagent_work(child_id)
    if entry is not None and entry.work_id == work_id and entry.launch_timed_out:
        return
    _subagent_work.unregister_subagent_work(
        child_id,
        work_id=work_id,
        remember_drained_delivery=True,
    )
    if server_client is not None:
        await _record_subagent_receipt(server_client, child_id, work_id)


async def _drain_inbox(
    inbox: asyncio.Queue[_JsonObject] | None,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
) -> str:
    """
    Non-blocking drain of the per-session inbox queue.

    Returns formatted completion payloads or "Inbox is empty."

    :param inbox: The session's asyncio.Queue, or ``None`` if
        no queue has been created yet.
    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Formatted string of completed tasks.
    """
    if inbox is None or inbox.empty():
        return "Inbox is empty — no completed tasks."
    items: list[str] = []
    retry_payloads: list[_JsonObject] = []
    while not inbox.empty():
        try:
            payload = inbox.get_nowait()
        except asyncio.QueueEmpty:
            break
        if payload.get("type") == "terminal_idle":
            try:
                items.append(_format_terminal_idle_item(payload))
            except ValueError as exc:
                _logger.warning(
                    "malformed terminal-idle inbox item ignored: %s",
                    exc,
                    exc_info=True,
                    extra={"session_id": conversation_id},
                )
                items.append(f"[System: malformed terminal_idle inbox item ignored — {exc}]")
            continue
        if payload.get("type") == "child_question":
            from omnigent.runtime import child_questions_stamp

            deadline = payload.get("parent_deadline")
            if isinstance(deadline, (int, float)) and deadline > time.time():
                if child_questions_stamp():
                    items.append(json.dumps(payload))
                else:
                    retry_payloads.append(payload)
            continue
        evaluation = await _evaluate_subagent_inbox_output(
            payload,
            server_client=server_client,
            conversation_id=conversation_id,
        )
        items.append(_format_async_task_item(evaluation.payload))
        if evaluation.retry_original:
            retry_payloads.append(payload)
        else:
            await _cleanup_drained_subagent_work(evaluation.payload, server_client=server_client)
    from omnigent.runner import subagent_work as _subagent_work

    for payload in retry_payloads:
        bounded_put(
            inbox,
            payload,
            cap=INBOX_CAP,
            what="sub-agent inbox",
            session_id=conversation_id,
            on_evict=_subagent_work.release_evicted_subagent_completion,
        )
    return "\n\n".join(items) if items else "Inbox is empty — no completed tasks."


async def _evaluate_async_tool_call_policy(
    tool_name: str,
    tool_args: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> bool:
    """
    Evaluate PHASE_TOOL_CALL policy for an out-of-turn background dispatch.

    Calls the AP server's policy-evaluate endpoint directly (no SSE
    round-trip, since the originating turn has already ended).

    ``arguments`` is sent as a dict (not a JSON string) so the server's policy
    context builder and argument-aware built-in policies (e.g. safety rules
    that inspect ``arguments.command``) see the same structure every in-turn
    evaluation path delivers.

    An ASK verdict parks the gate server-side (up to the policy's
    ``ask_timeout``) and blocks the background task until resolved or timed
    out — ``sys_cancel_async`` cannot interrupt a parked evaluation.

    :returns: ``True`` when the tool may proceed; ``False`` to DENY.
    """
    evaluation_id = f"poleval_async_{uuid.uuid4().hex[:12]}"
    phase = "PHASE_TOOL_CALL"
    try:
        try:
            arguments_dict: _JsonObject = json.loads(tool_args)
            if not isinstance(arguments_dict, dict):
                arguments_dict = {}
        except (json.JSONDecodeError, ValueError):
            arguments_dict = {}
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/policies/evaluate",
            json={
                "event": {"type": phase, "data": {"name": tool_name, "arguments": arguments_dict}}
            },
            timeout=_ASK_GATE_DELIVERY_TIMEOUT,
        )
        if resp.status_code == 200:
            result = _string_object_dict(resp.json())
            if result is None:
                return False
            action = result.get("result", "POLICY_ACTION_DENY")
            return bool(action == "POLICY_ACTION_ALLOW" or action == "POLICY_ACTION_UNSPECIFIED")
        _logger.warning(
            "async PHASE_TOOL_CALL policy evaluate returned %d for %s; denying",
            resp.status_code,
            evaluation_id,
            extra={"session_id": conversation_id},
        )
    except Exception:
        _logger.warning(
            "async PHASE_TOOL_CALL policy evaluate failed for %s; denying",
            evaluation_id,
            exc_info=True,
            extra={"session_id": conversation_id},
        )
    return False


def _spawn_async_tool(
    args: _JsonObject,
    *,
    session_inbox: asyncio.Queue[_JsonObject] | None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    server_client: httpx.AsyncClient | None,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    agent_name: str | None,
    runner_workspace: Path | None,
    mcp_manager: RunnerMcpManager | None,
    filesystem_registry: FilesystemRegistry | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    dispatch_actor: str | None = None,
) -> str:
    """
    Spawn a tool as a background asyncio.Task.

    Returns a handle immediately. On completion, the result is
    pushed to the session's inbox queue for ``sys_read_inbox``
    to drain, and a completed or failed result is reported through
    ``wake_on_async_result`` so the runner can wake the session.

    :param args: Must contain ``"tool"`` (target tool name) and
        ``"args"`` (JSON string of target tool arguments).
    :param filesystem_registry: Optional registry forwarded to
        ``execute_tool`` so that OS-env tools invoked via
        ``sys_call_async`` record file changes for the
        ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used by
        async terminal-tool launches.
    :param effective_harness: Harness the session actually runs, used to judge
        the target against the surface the session was advertised.
    :param wake_on_async_result: Called with ``(session_id, handle_id,
        tool_name, status)`` after a completed or failed result is queued.
        Cancelled results are not reported: whoever cancelled is not waiting.
    :param session_workspace: The session's own workspace, forwarded to
        ``execute_tool`` for file tools.
    :param dispatch_actor: Actor the result wake names, e.g. ``"alice@example.com"``;
        ``None`` posts it without one.
    :returns: JSON handle string with canonical ``handle_id``,
        plus compatibility ``task_id`` (identical value; remove in 0.8.0),
        ``tool_name``, ``status``, and ``message``. Prefer
        ``handle_id``; ``task_id`` exists only so older clients
        that still parse the pre-handle_id field keep working.
    """
    target_tool = args.get("tool")
    target_args = args.get("args", "{}")
    if not isinstance(target_tool, str) or not target_tool:
        return 'Error: sys_call_async requires "tool" argument'
    if not isinstance(target_args, str):
        return 'Error: sys_call_async requires string "args" argument'
    if target_tool == SysCallAsyncTool.name():
        return "Error: sys_call_async cannot dispatch itself"
    if target_tool == SysSessionCompactTool.name():
        return "Error: call sys_session_compact directly so compaction follows the current turn"
    if session_inbox is None or session_async_tasks is None:
        return "Error: async inbox not initialized for this session"
    if mcp_manager is None:
        refusal = _ungranted_tool_reason(target_tool, agent_spec, effective_harness)
        if refusal is not None:
            return f"Error: sys_call_async refused: {refusal}"

    handle_id = f"handle_{uuid.uuid4().hex[:12]}"
    cancel_event = asyncio.Event()

    from omnigent.runner import subagent_work as _subagent_work

    def _report(status: str, output: str) -> None:
        bounded_put(
            session_inbox,
            {"handle_id": handle_id, "tool_name": target_tool, "status": status, "output": output},
            cap=INBOX_CAP,
            what="sub-agent inbox",
            session_id=conversation_id,
            on_evict=_subagent_work.release_evicted_subagent_completion,
        )
        if status == "cancelled" or wake_on_async_result is None or conversation_id is None:
            return
        try:
            if dispatch_actor is not None:
                wake_on_async_result(
                    conversation_id, handle_id, target_tool, status, created_by=dispatch_actor
                )
            else:
                wake_on_async_result(conversation_id, handle_id, target_tool, status)
        except Exception:
            _logger.exception("async tool %s result wake failed", target_tool)

    async def _bg() -> str:
        """
        Background task: dispatch the tool and push result to inbox.

        Uses a cancel_event to bail out immediately when
        sys_cancel_async is called — asyncio.Task.cancel() alone
        can't interrupt asyncio.to_thread (the thread keeps running
        until the subprocess finishes).

        :returns: The tool output string.
        """
        try:
            # Evaluate PHASE_TOOL_CALL policy before executing. The originating
            # turn has already ended, so we call the AP server directly instead
            # of going through the SSE round-trip. ASK is treated as DENY —
            # there is no active turn to surface an approval prompt.
            if server_client is not None and conversation_id is not None:
                allowed = await _evaluate_async_tool_call_policy(
                    target_tool,
                    target_args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                )
                if not allowed:
                    result = "[Result suppressed by policy: PHASE_TOOL_CALL denied]"
                    _report("failed", result)
                    return result

            # Race the tool execution against the cancel event.
            exec_coro = execute_tool(
                tool_name=target_tool,
                arguments=target_args,
                server_client=server_client,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                agent_name=agent_name,
                runner_workspace=runner_workspace,
                local_tool_workdir=local_tool_workdir,
                mcp_manager=mcp_manager,
                session_inbox=session_inbox if target_tool in _TERMINAL_TOOLS else None,
                filesystem_registry=filesystem_registry,
                effective_harness=effective_harness,
                session_workspace=session_workspace,
            )
            execution_task = asyncio.create_task(exec_coro)
            cancellation_task = asyncio.create_task(cancel_event.wait())
            _done, pending = await asyncio.wait(
                [execution_task, cancellation_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancellation_task.done():
                # Drop the losing future (the tool coro). This cancels the
                # task/coroutine but cannot interrupt an underlying
                # asyncio.to_thread, so that thread may run to completion.
                for fut in pending:
                    fut.cancel()
                _report("cancelled", "")
                return ""
            # Drop the losing future (cancel_event.wait()) so it doesn't
            # linger as a pending task for the life of the session.
            for fut in pending:
                fut.cancel()
            result = execution_task.result()
            _report("completed", result)
            return result
        except asyncio.CancelledError:
            _report("cancelled", "")
            raise
        except Exception as exc:
            _logger.exception("async tool %s failed", target_tool)
            _report("failed", str(exc))
            return f"Error: {exc}"
        finally:
            session_async_tasks.pop(handle_id, None)

    bg_task = asyncio.create_task(_bg(), name=f"async-{handle_id}")
    session_async_tasks[handle_id] = (bg_task, cancel_event)

    return json.dumps(
        {
            "handle_id": handle_id,
            # Compatibility alias for older clients; remove in 0.8.0.
            "task_id": handle_id,
            "tool_name": target_tool,
            "status": "in_progress",
            "message": (
                f"[System: {target_tool} dispatched as background "
                f"task {handle_id}. Result will appear in your "
                f"inbox — call sys_read_inbox to check. If your turn "
                f"ends first, the runtime posts a `[System: background "
                f"task {handle_id} ... finished ...]` wake notice into "
                f"this session; that notice comes from the runtime, not "
                f"from a person. To abort, call sys_cancel_async with "
                f"handle_id={handle_id!r}.]"
            ),
        }
    )


def _cancel_async_tool_result(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
) -> _CancelAsyncToolResult:
    """
    Cancel an in-flight local async tool by handle id.

    Signals the cancel_event so the background task's
    ``asyncio.wait`` returns immediately — the underlying
    thread may keep running but the task won't block on it.

    :param args: Must contain ``"handle_id"`` (``"task_id"`` is
        accepted as a legacy alias).
    :returns: Structured local-cancel result. ``try_subagent_cancel``
        is true only when no local async task matched.
    """
    handle_id = args.get("handle_id") or args.get("task_id")
    if not isinstance(handle_id, str) or not handle_id:
        return _CancelAsyncToolResult('Error: sys_cancel_async requires "handle_id"')
    if session_async_tasks is None:
        return _CancelAsyncToolResult("Error: async inbox not initialized for this session")
    entry = session_async_tasks.get(handle_id)
    if entry is None:
        return _CancelAsyncToolResult(
            f"Error: no in-flight task with handle_id {handle_id}",
            try_subagent_cancel=True,
        )
    _task, cancel_event = entry
    # Signal the event — _bg's asyncio.wait returns immediately.
    # Don't call task.cancel(): the CancelledError races with
    # the event check and can prevent the inbox push.
    cancel_event.set()
    return _CancelAsyncToolResult(json.dumps({"cancelled": True, "handle_id": handle_id}))


def _cancel_async_tool(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
) -> str:
    """
    Cancel an in-flight async tool by handle_id.

    :param args: Must contain ``"handle_id"`` (``"task_id"`` is
        accepted as a legacy alias).
    :param session_async_tasks: Per-session async task map, or
        ``None`` when async inbox state is unavailable.
    :returns: Confirmation or error string.
    """
    return _cancel_async_tool_result(
        args,
        session_async_tasks=session_async_tasks,
    ).output


async def _execute_task_lifecycle_tool(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``sys_cancel_task``.

    The generic cancel path first tries the in-memory async dispatches
    tracked in ``session_async_tasks``. If no async tool handle matches,
    it falls through to the sub-agent work registry so handles returned
    by ``sys_session_send`` can be cancelled by task id.

    :param args: Parsed JSON arguments from the LLM.
    :param session_async_tasks: Per-session async task map
        from ``create_runner_app``.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON-encoded result string.
    """
    async_result = _cancel_async_tool_result(
        args,
        session_async_tasks=session_async_tasks,
    )
    if not async_result.try_subagent_cancel:
        return async_result.output
    return await _cancel_subagent_task(
        args,
        conversation_id=conversation_id,
        server_client=server_client,
    )


def _cached_subagent_cancel_result(task_id: str, status: str) -> str:
    """Return the cached terminal status for a sub-agent cancel."""
    return json.dumps(
        {
            "cancelled": status == "cancelled",
            "task_id": task_id,
            "status": status,
        }
    )


def _best_effort_cancel_result(task_id: str, status: str) -> str:
    """Return an explicit unconfirmed cancel for harnesses without a hard-stop."""
    return json.dumps(
        {
            "cancel_requested": True,
            "cancel_confirmed": False,
            "best_effort": True,
            "task_id": task_id,
            "status": status,
            "message": (
                "Interrupt forwarded, but no runner-side hard-stop is wired for "
                "this harness; the child may keep running and no terminal inbox "
                "status is guaranteed."
            ),
        }
    )


def _unconfirmed_hard_stop_result(task_id: str, *, status: str) -> str:
    """Return an explicit failed-to-confirm hard-stop.

    A ``stop_session`` 503 is a kill failure, not proof the pane is gone
    (Claude already maps ``TmuxSessionNotAdvertised`` to 204; ``_uniform_stop``
    503s any ``RuntimeError``, including a transient tmux error on a live
    pane). Callers must not treat this as a cached terminal / ``absent``
    result.
    """
    return json.dumps(
        {
            "cancelled": False,
            "cancel_requested": True,
            "cancel_confirmed": False,
            "best_effort": True,
            "task_id": task_id,
            "status": status,
            "message": (
                "Hard-stop failed; the native worker may still be running. "
                "Cleanup is not confirmed."
            ),
        }
    )


async def _native_child_pane_alive(task_id: str, wrapper_label: str | None) -> bool:
    """Probe whether a failed native child's pane still answers.

    ``failed`` does not say whether the harness process is still resident: a
    required-terminal exit fails the entry after the process died, while a
    harness-side failure can leave the pane alive. A failed entry earns a
    hard-stop only when its registered pane is verifiably alive; a dead pane
    is already gone, so the cached terminal failure is the truthful answer.
    A later ``stop_session`` 503 is *not* used as a gone signal — that status
    means the kill attempt failed (see :func:`_unconfirmed_hard_stop_result`).

    The probe reads this runner's terminal registry, which sees the child's
    pane only because sub-agent sessions run co-located on the parent's
    runner. If that ever changes, this returns ``False`` and a live failed
    child degrades to the cached status instead of a hard-stop.
    """
    from omnigent.runner.native.interrupt import native_agent_for_cancel
    from omnigent.runtime import get_terminal_registry

    agent = native_agent_for_cancel(wrapper_label)
    if agent is None:
        return False
    try:
        instance = get_terminal_registry().get(task_id, agent.terminal_name, "main")
    except RuntimeError:
        return False
    if instance is None:
        return False
    try:
        return await instance.is_alive()
    except (OSError, RuntimeError):
        return False


async def _post_session_stop(
    server_client: httpx.AsyncClient, task_id: str
) -> tuple[int | None, str | None]:
    """Hard-stop one stop-capable native child through the server.

    :returns: ``(status_code, error)``. ``error`` is ``None`` on 2xx.
        Transport failures use ``status_code is None``.
    """
    try:
        resp = await server_client.post(
            f"{_session_url(task_id)}/events",
            json={"type": "stop_session", "data": {}},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return None, f"Error: sys_cancel_task stop_session failed: {type(exc).__name__}: {exc}"
    if resp.status_code >= 400:
        return resp.status_code, (
            f"Error: sys_cancel_task stop_session returned {resp.status_code}: {resp.text[:200]}"
        )
    return resp.status_code, None


async def _cancel_evicted_native_subagent(
    task_id: str,
    *,
    conversation_id: str,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Stop an owned stop-capable native child after its work entry was evicted.

    Ownership is still verified against the snapshot's ``parent_session_id``
    and the wrapper must name a harness with a runner-side hard-stop — an
    evicted entry means the parent no longer knows the child's state, so
    trusting the caller's task id alone could stop someone else's session.
    """
    from omnigent.runner.native.interrupt import native_cancel_capability

    if server_client is None:
        return "Error: sys_cancel_task requires server access for sub-agent tasks"
    try:
        resp = await _get_session_metadata(server_client, task_id, timeout=10.0)
    except (httpx.HTTPError, ValueError) as exc:
        return f"Error: sys_cancel_task lookup failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return f"Error: no in-flight task with task_id {task_id}"
    snapshot = resp.json()
    labels = snapshot.get("labels") if isinstance(snapshot, dict) else None
    wrapper = labels.get(_SESSION_WRAPPER_LABEL_KEY) if isinstance(labels, dict) else None
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("parent_session_id") != conversation_id
        or not isinstance(wrapper, str)
        or native_cancel_capability(wrapper) != "stop"
    ):
        return f"Error: no in-flight task with task_id {task_id}"
    # A 503 is a failed kill, not proof the pane is gone. Report an explicit
    # unconfirmed result rather than ``absent`` / a cached terminal status.
    status_code, stop_error = await _post_session_stop(server_client, task_id)
    if stop_error is not None:
        if status_code == 503:
            return _unconfirmed_hard_stop_result(task_id, status="unknown")
        return stop_error
    return json.dumps({"cancelled": True, "task_id": task_id, "status": "cancelled"})


async def _cancel_subagent_task(
    args: _JsonObject,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Cancel a running sub-agent worker, routing by the child's harness.

    The cancel event is chosen from ``native_cancel_capability``, which
    mirrors the child runner's ``NativeInterruptRunner.stop`` dispatch
    (Claude plus the ``_UNIFORM_STOP`` natives):

    * stop-capable natives — POST ``stop_session``: the child runner
      hard-stops the worker, marks the work entry cancelled, delivers a
      terminal payload to the parent inbox and auto-wakes it. A bare
      interrupt only cancelled the current turn and left the worker
      process alive; a stop frees it. A ``failed`` stop-capable entry
      still routes when its pane answers the liveness probe — failed
      does not mean exited. A dead pane returns the cached terminal
      failure without a stop attempt (already gone). A live pane whose
      ``stop_session`` returns 503 is reported as an unconfirmed /
      best-effort cancel: the kill failed and the worker may still be
      running.
    * best-effort natives (Codex, Pi, Antigravity, OpenCode) and
      in-process harnesses — POST ``interrupt``. No runner-side
      hard-stop is wired for them, so the result is reported
      best-effort rather than implying process termination.

    :param args: Tool arguments containing ``task_id`` or
        ``handle_id``, e.g. ``{"task_id": "conv_child456"}``.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON cancellation result.
    """
    from omnigent.runner import subagent_work as _subagent_work
    from omnigent.runner.native.interrupt import native_cancel_capability

    task_id = args.get("task_id") or args.get("handle_id")
    if not task_id:
        return 'Error: sys_cancel_task requires "task_id"'
    if conversation_id is None:
        return "Error: sys_cancel_task requires conversation_id"
    entry = _subagent_work.get_subagent_work(str(task_id))
    if entry is None:
        return await _cancel_evicted_native_subagent(
            str(task_id),
            conversation_id=conversation_id,
            server_client=server_client,
        )
    if entry.parent_session_id != conversation_id:
        return f"Error: no in-flight task with task_id {task_id}"
    # A dispatched child sits in ``launching`` until its runtime emits a real
    # busy edge (see ``mark_subagent_work_started``). Cancellation must still
    # route to the child during that window — otherwise cancelling a slow-to-
    # start sub-agent would silently no-op and leave it running. A failed
    # stop-capable native entry still falls through when its pane is alive.
    capability = native_cancel_capability(entry.wrapper_label)
    can_stop_failed = (
        capability == "stop"
        and entry.status == "failed"
        and await _native_child_pane_alive(str(task_id), entry.wrapper_label)
    )
    if entry.status not in ("launching", "running", "waiting") and not can_stop_failed:
        return _cached_subagent_cancel_result(str(task_id), entry.status)
    if server_client is None:
        return "Error: sys_cancel_task requires server access for sub-agent tasks"

    event_type = "stop_session" if capability == "stop" else "interrupt"

    try:
        resp = await server_client.post(
            f"{_session_url(task_id)}/events",
            # Bare control events 422 on servers that require body.data.
            json={"type": event_type, "data": {}},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return f"Error: sys_cancel_task {event_type} failed: {type(exc).__name__}: {exc}"
    if resp.status_code >= 400:
        if capability == "stop" and resp.status_code == 503:
            return _unconfirmed_hard_stop_result(str(task_id), status=entry.status)
        return (
            f"Error: sys_cancel_task {event_type} returned {resp.status_code}: {resp.text[:200]}"
        )

    updated = _subagent_work.get_subagent_work(str(task_id)) or entry
    if updated.status == "cancelled":
        return json.dumps({"cancelled": True, "task_id": task_id, "status": "cancelled"})
    if capability == "best_effort":
        return _best_effort_cancel_result(str(task_id), updated.status)
    return json.dumps(
        {
            "cancel_requested": True,
            "cancel_confirmed": False,
            "task_id": task_id,
            "status": updated.status,
            "message": (
                "Cancel requested; cancellation has not been confirmed yet. "
                "Use sys_read_inbox to observe terminal status."
            ),
        }
    )


def _inject_orchestrator_skills(
    skills: list[SkillSpec],
    agent_spec: AgentSpec | None,
) -> list[SkillSpec]:
    """
    Auto-inject built-in platform skills for every omnigent agent.

    The ``build-omnigent`` skill teaches the LLM how to author valid
    agent configs. Every agent on the platform should have access to it
    — whether it declares ``tools.agents`` or not — so that any
    ``omnigent claude`` user can author and launch new agents. The
    skill is injected from the canonical source at
    ``omnigent/onboarding/agent/skills/build-omnigent/`` when not
    already present in the bundled set.

    :param skills: The agent's current skill list (bundled +
        potentially others); mutated in-place and returned.
    :param agent_spec: The session's AgentSpec (unused after the gate
        removal; retained for call-site compatibility).
    :returns: The (possibly augmented) skill list.
    """
    del agent_spec  # no longer gated; inject unconditionally
    existing_names = {getattr(s, "name", None) for s in skills}
    if "build-omnigent" in existing_names:
        return skills
    from omnigent.spec.parser import _discover_skills

    onboarding_skills_dir = (
        Path(__file__).resolve().parent.parent / "onboarding" / "agent" / "skills"
    )
    if not onboarding_skills_dir.is_dir():
        return skills
    for spec in _discover_skills(onboarding_skills_dir, skipped=[]):
        if spec.name == "build-omnigent":
            skills.append(spec)
            break
    return skills


def _execute_skill_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
    workflows_enabled: bool = False,
    session_triggers_enabled: bool = False,
    session_skills: frozenset[str] = frozenset(),
) -> str:
    """
    Runner-local handler for ``load_skill`` and ``read_skill_file``.

    Both tools are built from one registry — the agent spec's bundled
    skills merged with host-scope discovery and enabled framework fallbacks —
    so anything ``load_skill`` can load, ``read_skill_file`` can read.

    :param tool_name: ``"load_skill"`` or ``"read_skill_file"``.
    :param args: Parsed JSON arguments from the LLM.
    :param agent_spec: The session's AgentSpec.
    :param runner_workspace: The runner's workspace path for
        host-scope skill discovery.
    :param workflows_enabled: Whether the server enables workflow skills; the
        others, such as ``space``, follow the spec's tool groups.
    :param session_skills: The skills the server offers this session, such as
        ``setup-project`` for a Factory project's Lead.
    :returns: Tool output string.
    """
    from omnigent.spec.skill_sources import framework_skills
    from omnigent.spec.types import AgentSpec
    from omnigent.tools.builtins.load_skill import LoadSkillTool
    from omnigent.tools.builtins.read_skill_file import ReadSkillFileTool

    bundled_skills = list(getattr(agent_spec, "skills", None) or [])
    skills_filter = getattr(agent_spec, "skills_filter", "all")
    # Auto-inject the build-omnigent skill for agents that opt into the
    # orchestration surface (tools.agents). This teaches the LLM how to
    # author valid agent configs via sys_os_write without requiring the
    # agent's own bundle to ship a skills/ directory.
    bundled_skills = _inject_orchestrator_skills(bundled_skills, agent_spec)

    # Both tools must resolve the same registry: a skill load_skill can load
    # from host scope must have its files readable too.
    load_tool = LoadSkillTool(
        bundled_skills,
        agent_root=runner_workspace,
        skills_filter=skills_filter,
        fallback_skills=(
            framework_skills(
                agent_spec,
                workflows_enabled=workflows_enabled,
                session_triggers_enabled=session_triggers_enabled,
                session_skills=session_skills,
            )
            if isinstance(agent_spec, AgentSpec)
            else []
        ),
    )
    tool: Tool = load_tool if tool_name == "load_skill" else ReadSkillFileTool(load_tool.skills)

    arguments_json = json.dumps(args)
    from omnigent.tools.base import ToolContext

    ctx = ToolContext(task_id="", conversation_id="", agent_id="")
    return tool.invoke(arguments_json, ctx)
