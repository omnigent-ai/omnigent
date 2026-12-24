"""Shared constants, state, and small dataclasses for the sessions routes.

Leaf module: imports no sibling ``_sessions`` module. Holds the mutable
caches/registries/task-sets and immutable config the helpers and router share,
so a single instance is imported by reference across the package.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from itertools import count
from typing import Any

import cachetools
import httpx
from pydantic import TypeAdapter

from omnigent._platform import normalize_interactive_shells
from omnigent._wrapper_labels import (
    ACP_SUBAGENT_ID_LABEL_KEY,
    ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE,
    WRAPPER_LABEL_KEY,
)
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.workspace_cache import WorkspaceScopedCache, WorkspaceScopedSet
from omnigent.entities.conversation import (
    ITEM_TYPE_TO_DATA_CLS,
)
from omnigent.errors import WrongReplicaError
from omnigent.harness_capabilities import ForkHistory
from omnigent.harness_plugins import (
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
    CURSOR_NATIVE_CODING_AGENT,
    DEVIN_NATIVE_CODING_AGENT,
    KIRO_NATIVE_CODING_AGENT,
    OPENCODE_NATIVE_CODING_AGENT,
    PI_NATIVE_CODING_AGENT,
    harness_capabilities,
)
from omnigent.native.elicitation_reattach import PRE_RESOLVED_ELICITATION_TTL_S
from omnigent.runner.routing import ROUTING_LABEL_KEYS, RunnerRouter
from omnigent.runtime.conversation_events import (
    TERMINAL_RESPONSE_EVENT_TYPES as _TERMINAL_RESPONSE_EVENT_TYPES,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.launch_resolver import (
    _ANTIGRAVITY_NATIVE_HARNESS,
    _CLAUDE_NATIVE_HARNESS,
    _CODEX_NATIVE_HARNESS,
    _CURSOR_NATIVE_HARNESS,
    _KIMI_NATIVE_HARNESS,
    _MAX_TERMINAL_LAUNCH_ARG_LEN,
    _MAX_TERMINAL_LAUNCH_ARGS,
)
from omnigent.server.schemas import (
    BackgroundTaskInfo,
    McpServerStartup,
    SandboxStatus,
    ServerStreamEvent,
)
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL as _TURN_LEVEL_CAP_LABEL
from omnigent.spec.types import (
    StateUpdate,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
)

# Pinned to the historical module path so log records keep landing on the
# ``omnigent.server.routes.sessions`` logger after the split into this package.
_logger = logging.getLogger("omnigent.server.routes.sessions")


_INTERRUPT_TYPE: str = "interrupt"


_APPROVAL_TYPE: str = "approval"


_MCP_ELICITATION_TYPE: str = "mcp_elicitation"


_COMPACT_TYPE: str = "compact"


# Starts a fresh context in a native session's own terminal (the vendor /clear).
_CLEAR_TYPE: str = "clear"


_SLASH_COMMAND_TYPE: str = "slash_command"


_STOP_SESSION_TYPE: str = "stop_session"


_RETRY_SESSION_TYPE: str = "retry_session"


# Moves a native session's running tasks to the background (Claude Code's Ctrl+B).
_RUN_IN_BACKGROUND_TYPE: str = "run_in_background"


_EXTERNAL_ASSISTANT_MESSAGE_TYPE: str = "external_assistant_message"


_EXTERNAL_CONVERSATION_ITEM_TYPE: str = "external_conversation_item"


_EXTERNAL_OUTPUT_TEXT_DELTA_TYPE: str = "external_output_text_delta"


_EXTERNAL_TOOL_OUTPUT_DELTA_TYPE: str = "external_tool_output_delta"


_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE: str = "external_output_reasoning_delta"


_EXTERNAL_SESSION_INTERRUPTED_TYPE: str = "external_session_interrupted"


_EXTERNAL_SESSION_SUPERSEDED_TYPE: str = "external_session_superseded"
# Transient /btw side-chat overlay: the claude-native forwarder scrapes a
# settled ``/btw`` exchange from the pane and posts it here to be broadcast
# (never persisted) so the web UI shows the ephemeral overlay.
_EXTERNAL_BTW_SIDECHAT_TYPE: str = "external_btw_sidechat"
# Transient /btw overlay dismiss: the web UI posts this when the reader closes
# the side-chat overlay (Escape / ✕), and the server forwards an Escape to the
# pane so the terminal's own ``/btw`` overlay closes in lockstep.
_EXTERNAL_BTW_DISMISS_TYPE: str = "external_btw_dismiss"


_EXTERNAL_ELICITATION_RESOLVED_TYPE: str = "external_elicitation_resolved"


_EXTERNAL_SESSION_STATUS_TYPE: str = "external_session_status"


_SUBAGENT_STATUS_TYPE: str = "subagent.status"


_EXTERNAL_SESSION_STATUS_VALUES: frozenset[str] = frozenset(
    {"idle", "running", "waiting", "failed"}
)


# Work that outlives the ended turn (a background shell, a Codex goal running
# between turns). Sidebar-only: it publishes no status edge.
_EXTERNAL_BACKGROUND_WORK_TYPE: str = "external_background_work"


_EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT: int = 1000


_EXTERNAL_COMPACTION_STATUS_TYPE: str = "external_compaction_status"


_EXTERNAL_COMPACTION_STATUS_VALUES: frozenset[str] = frozenset(
    {"in_progress", "completed", "failed"}
)


_EXTERNAL_MCP_STARTUP_TYPE: str = "external_mcp_startup"


_EXTERNAL_MCP_STARTUP_STATUS_VALUES: frozenset[str] = frozenset(
    {"starting", "ready", "failed", "cancelled"}
)


_EXTERNAL_SESSION_USAGE_TYPE: str = "external_session_usage"

# PRs a runner discovered for its session, as ``{"prs": [...]}``; the server merges them.
_EXTERNAL_PULL_REQUESTS_TYPE: str = "external_pull_requests"


_EXTERNAL_MODEL_CHANGE_TYPE: str = "external_model_change"


_EXTERNAL_PERMISSION_MODE_CHANGE_TYPE: str = "external_permission_mode_change"


_EXTERNAL_SESSION_TITLE_TYPE: str = "external_session_title"


_EXTERNAL_MODEL_OPTIONS_TYPE: str = "external_model_options"


_EXTERNAL_REASONING_EFFORT_CHANGE_TYPE: str = "external_reasoning_effort_change"


_EXTERNAL_SUBAGENT_START_TYPE: str = "external_subagent_start"


_EXTERNAL_ACP_SUBAGENT_START_TYPE: str = "external_acp_subagent_start"


# Stable id an ACP agent gave the sub-agent it spawned (Devin's ``agentId``);
# the idempotency key for the child row. Unlike the native families there is no
# ``omnigent.wrapper`` value: an ACP sub-agent runs the SAME harness as its
# parent, so leaving the wrapper unset lets the child's harness resolve to the
# parent's (e.g. ``devin``) and the UI label it accordingly, instead of
# mislabeling it as another vendor.
_ACP_SUBAGENT_ID_LABEL_KEY = ACP_SUBAGENT_ID_LABEL_KEY


_ACP_SUBAGENT_DESCRIPTION_LABEL_KEY = "omnigent.acp.subagent_description"


_CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE = "claude-code-native-ui-subagent"


_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY = "omnigent.claude_native.subagent_id"


_CLAUDE_NATIVE_TOOL_USE_ID_LABEL_KEY = "omnigent.claude_native.tool_use_id"


_CLAUDE_NATIVE_DESCRIPTION_LABEL_KEY = "omnigent.claude_native.description"


_EXTERNAL_CODEX_SUBAGENT_START_TYPE: str = "external_codex_subagent_start"


_CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE = "codex-native-ui-subagent"


_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY = "omnigent.codex_native.subagent_thread_id"


_CODEX_NATIVE_SUBAGENT_PARENT_THREAD_ID_LABEL_KEY = "omnigent.codex_native.parent_thread_id"


_CODEX_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY = "omnigent.codex_native.collab_tool_call_id"


_CODEX_NATIVE_SUBAGENT_PROMPT_LABEL_KEY = "omnigent.codex_native.prompt"


_CODEX_NATIVE_SUBAGENT_NICKNAME_LABEL_KEY = "omnigent.codex_native.agent_nickname"


_CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY = "omnigent.codex_native.agent_role"


_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY = CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY


# Current approval/sandbox mode of a live codex-native session. ``terminal_launch_args``
# carries the persisted CLI form; this label is the read-back the web picker prefers,
# mirroring ``_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY``.
_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY = "omnigent.codex_native.approval_mode"


_EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE: str = "external_codex_collaboration_mode_change"


_EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE: str = "external_codex_approval_mode_change"


_CODEX_NATIVE_COLLABORATION_MODES: frozenset[str] = frozenset({"default", "plan"})


# Current permission mode of a live claude-native session.
# ``terminal_launch_args`` records only the launch mode, so this label is what
# the web UI reads back after a reload.
_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY = "omnigent.claude_native.permission_mode"
_CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY = (
    "omnigent.claude_native.permission_mode_revision"
)
# The owner-selected approval-skipping or approval-asking mode used to authorize relaunch.
_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY = "omnigent.claude_native.launch_permission_mode"


# Permission modes switchable on a running session — the ones Claude
# Code's shift+tab cycle can reach. Mirrors
# ``claude_native_bridge.CYCLEABLE_PERMISSION_MODES``; ``dontAsk`` and
# ``bypassPermissions`` are launch-only and rejected on PATCH.
_CLAUDE_NATIVE_PERMISSION_MODES: frozenset[str] = frozenset(
    {"default", "acceptEdits", "plan", "auto"}
)
# Modes the forwarder can read off the pane footer. A session launched into
# ``bypassPermissions`` or ``dontAsk`` reports it so the label and picker show
# the real mode; neither is a PATCH target.
_CLAUDE_NATIVE_READABLE_PERMISSION_MODES: frozenset[str] = _CLAUDE_NATIVE_PERMISSION_MODES | {
    "bypassPermissions",
    "dontAsk",
}
# Modes that need a matching owner choice to relaunch.
_CLAUDE_NATIVE_OWNER_PERMISSION_MODES: frozenset[str] = frozenset(
    {"auto", "acceptEdits", "bypassPermissions", "dontAsk"}
)


_CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK = "Codex"


_EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE: str = "external_antigravity_subagent_start"


_ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE = ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE


_ANTIGRAVITY_NATIVE_SUBAGENT_CASCADE_ID_LABEL_KEY = (
    "omnigent.antigravity_native.subagent_cascade_id"
)


_ANTIGRAVITY_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY = "omnigent.antigravity_native.tool_call_id"


_ANTIGRAVITY_NATIVE_SUBAGENT_ROLE_LABEL_KEY = "omnigent.antigravity_native.agent_role"


_ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY = "omnigent.antigravity_native.agent_type"


# Title head for a child whose ``subagentSpec`` named no role. agy always sends
# one in practice; this only keeps the ``"<head>:<tail>"`` title parseable (the
# Agents rail splits on the first colon) if it ever stops.
_ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK = "subagent"


_LAST_CONTEXT_TOKENS_LABEL_KEY: str = "omnigent.last_context_tokens"


_LAST_CONTEXT_WINDOW_LABEL_KEY: str = "omnigent.last_context_window"


_LAST_TASK_ERROR_AT_LABEL_KEY: str = "omnigent.last_task_error_at"


_LAST_TASK_ERROR_CODE_LABEL_KEY: str = "omnigent.last_task_error_code"


_LAST_TASK_ERROR_MESSAGE_LABEL_KEY: str = "omnigent.last_task_error_message"


_LAST_TASK_ERROR_AGENT_NAME_LABEL_KEY: str = "omnigent.last_task_error_agent_name"


# Optional structured failure fields (present when the runner classified the
# failure — see ``omnigent.runner.launch_failure``), persisted so a reload
# renders the same clear failure card instead of only the raw code + message.
_LAST_TASK_ERROR_TITLE_LABEL_KEY: str = "omnigent.last_task_error_title"


_LAST_TASK_ERROR_CAUSE_LABEL_KEY: str = "omnigent.last_task_error_cause"


_LAST_TASK_ERROR_REMEDIATION_LABEL_KEY: str = "omnigent.last_task_error_remediation"


# The persisted item a ``runner_rejected_event`` failure refers to, so a client
# whose POST answer was lost can tell its own refused send from another message's
# rejection when the snapshot comes back. Empty for failures without an item.
_LAST_TASK_ERROR_ITEM_ID_LABEL_KEY: str = "omnigent.last_task_error_item_id"


# The runner bound when this failure was recorded, so a later exit from a
# different runner attempt surfaces its own startup failure instead of hiding
# behind this stale cause. Empty when unknown (treated as the current runner's).
_LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY: str = "omnigent.last_task_error_runner_id"


_LABEL_VALUE_MAX_LEN: int = LABEL_VALUE_MAX_LEN


_EXTERNAL_SESSION_TODOS_TYPE: str = "external_session_todos"


_CLAUDE_NATIVE_WRAPPER_LABEL_KEY = WRAPPER_LABEL_KEY
_INTERRUPT_LABEL_KEYS = (
    *ROUTING_LABEL_KEYS,
    WRAPPER_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
)


_CLAUDE_NATIVE_WRAPPER_LABEL_VALUE = CLAUDE_NATIVE_CODING_AGENT.wrapper_label


_CLAUDE_NATIVE_UI_LABEL_KEY = "omnigent.ui"


_CLAUDE_NATIVE_UI_LABEL_VALUE = "terminal"


_CLAUDE_NATIVE_MODEL = CLAUDE_NATIVE_CODING_AGENT.agent_name


_CODEX_NATIVE_WRAPPER_LABEL_VALUE = CODEX_NATIVE_CODING_AGENT.wrapper_label


_CODEX_NATIVE_MODEL = CODEX_NATIVE_CODING_AGENT.agent_name


_OPENCODE_NATIVE_WRAPPER_LABEL_VALUE = OPENCODE_NATIVE_CODING_AGENT.wrapper_label


_CURSOR_NATIVE_WRAPPER_LABEL_VALUE = CURSOR_NATIVE_CODING_AGENT.wrapper_label


_KIRO_NATIVE_WRAPPER_LABEL_VALUE = KIRO_NATIVE_CODING_AGENT.wrapper_label


_DEVIN_NATIVE_WRAPPER_LABEL_VALUE = DEVIN_NATIVE_CODING_AGENT.wrapper_label


_EXTERNAL_DEVIN_SUBAGENT_START_TYPE: str = "external_devin_subagent_start"


_DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE = "devin-native-ui-subagent"


# Devin's ``run_subagent`` spawns a background sub-agent whose ``agent_id`` (the
# idempotency key for the child row) rides only free text in the tool result; a
# child mirrors that sub-agent's transcript, reconstructed from the parent's
# ``message_nodes`` forest.
_DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY = "omnigent.devin_native.subagent_agent_id"


_DEVIN_NATIVE_SUBAGENT_TOOL_USE_ID_LABEL_KEY = "omnigent.devin_native.run_subagent_tool_use_id"


_DEVIN_NATIVE_SUBAGENT_TITLE_LABEL_KEY = "omnigent.devin_native.subagent_title"


_DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK = "Devin"


_PI_NATIVE_WRAPPER_LABEL_VALUE = PI_NATIVE_CODING_AGENT.wrapper_label


_CLAUDE_NATIVE_MESSAGE_TIMEOUT_S = 30.0


_NATIVE_TERMINAL_START_FAILED_CODE = "native_terminal_start_failed"


_NATIVE_TERMINAL_ENSURE_FAILED_CODE = "native_terminal_ensure_failed"


_NATIVE_POLICY_NOT_ENFORCED_CODE = "native_policy_not_enforced"


_HOST_BOUND_RUNNER_CONNECT_GRACE_S = 10.0


_HOST_RECONNECT_GRACE_S = 30.0


_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S = 30.0


# A host that confirmed the spawn has a runner process that may still be
# booting (slow imports on a busy machine), so it earns a longer connect wait.
_ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR = 2.0


# A launch stops following runners that messages relaunch after this long, so a
# host that keeps failing to start one still settles the launch and its rollback.
_MANAGED_RUNNER_REPLACEMENT_WAIT_S = 15 * 60.0


_HOST_RUNNER_STATUS_TIMEOUT_S = 3.0


_MANAGED_RESUMABLE_TUNNEL_STALE_S = 30.0


_RUNNER_CONVICTION_POLL_S = 0.25


# Lookups, and the gap between them, when resolving a connected runner's client.
_RUNNER_CLIENT_RESOLVE_ATTEMPTS = 3


_RUNNER_CLIENT_RESOLVE_RETRY_S = 2.0


_HOST_LAUNCH_RESULT_TIMEOUT_S = 10.0


_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S = 86400.0


# custom-lint: disable-next=workspace-scoped-cache -- server-minted action_id
_browser_action_registry: dict[str, asyncio.Future[dict[str, Any]]] = {}  # -> parked Future


# custom-lint: disable-next=workspace-scoped-cache -- server-minted action_id
_browser_action_owners: dict[str, str] = {}  # -> issuing session_id (result POST must match)


# custom-lint: disable-next=workspace-scoped-cache -- server-minted action_id
_browser_action_claims: dict[str, str] = {}


# custom-lint: disable-next=workspace-scoped-cache -- server-minted action_id
_browser_action_claim_events: dict[str, asyncio.Event] = {}


@dataclass
class _BrowserMacChromeAction:
    """An action the session owner's Mac Chrome may run, from the session's own runner."""

    # The session's binding label when the action was issued (device and generation),
    # and the device it names; ``None`` when it had none.
    binding: str | None
    bound_device: str | None
    # Set to end the head start early: the bound device claimed, was refused or
    # declined, or there is no bound device to wait for. Running out of time is
    # ``head_start_ends_at``, which the waiting claim times out on.
    head_start_over: asyncio.Event
    head_start_ends_at: float


# custom-lint: disable-next=workspace-scoped-cache -- server-minted action_id
_browser_action_mac_chrome: dict[str, _BrowserMacChromeAction] = {}


# The Electron relay claims before doing browser work, so this only budgets
# event delivery plus the claim round-trip. Keep it short enough that a generic
# stream subscriber cannot recreate the old 30-second no-renderer stall.
_BROWSER_ACTION_CLAIM_GRACE_S = 2.0


_BROWSER_ACTION_AWAIT_S = 30.0


# An embedded claim on a bound, eligible action briefly waits for the bound device's
# ``mac_chrome`` claim, a round trip on a remote link; well under the claim grace above.
# That device's decline or refusal ends the wait early.
_BROWSER_ACTION_MAC_CHROME_HEAD_START_S = 0.75


_BROWSER_ACTION_NO_RENDERER_RESULT: dict[str, Any] = {"error": "no browser renderer is connected"}


_BROWSER_ACTION_TIMEOUT_RESULT: dict[str, Any] = {
    "error": "browser action timed out — is the session open in the Omnigent desktop app?"
}


_CLAUDE_NATIVE_EDIT_TOOLS: frozenset[str] = frozenset(
    {"Edit", "Write", "MultiEdit", "NotebookEdit"}
)


_CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS: frozenset[str] = frozenset(
    {"ExitPlanMode", "AskUserQuestion"}
)


_CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S = 86400.0


_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S = 86400.0


_CURSOR_NATIVE_PERMISSION_HOOK_TIMEOUT_S = 86400.0


_NATIVE_PERMISSION_HOOK_TIMEOUT_S = 86400.0


_PI_EXTENSION_UI_HOOK_TIMEOUT_S = 86400.0


_HARNESS_PRE_RESOLVED_ELICITATION_TTL_S = PRE_RESOLVED_ELICITATION_TTL_S


_HARNESS_PRE_RESOLVED_ELICITATION_MAX_ENTRIES = 1024


# How long a severed elicitation's card survives before it is cleared, giving a
# hook retry time to re-park the same id. Wide enough to absorb a slow re-POST
# (a lapsed token costs a re-mint round trip) so a still-blocked prompt is not
# flipped to "Resolved elsewhere" between polls; a hook that died for real just
# leaves the card up this much longer.
_HARNESS_ELICITATION_REPARK_GRACE_S = 30.0


# How long an archive defers tearing down the session's runner, giving an Undo's
# unarchive time to land first. When the teardown fires it re-reads the persisted
# archived flag and skips if the session was unarchived, so any Undo whose
# unarchive PERSISTS before this fires keeps the runner — across replicas, since
# the guard is the shared row, not an in-memory timer.
#
# MUST stay above the client Undo pill's total lifetime, which the pill caps at
# ARCHIVE_UNDO_MAX_LIFETIME_MS (5s) in web/src/shell/archiveUndoToast.tsx. The
# pill merges successive archives, so without that cap it could linger past this
# grace and offer an Undo AFTER the teardown already ran — and the re-check
# can't un-stop a runner. The cap keeps the pill's Undo window inside this grace.
_ARCHIVE_STOP_UNDO_GRACE_S = 8.0


_HOOK_ELICITATION_ID_RE = re.compile(r"^elicit_[a-z]+_[0-9a-f]{32}$")


_EVALUATE_HOOK_ELICITATION_ID_RE = re.compile(r"^elicit_evaluate_[0-9a-f]{32}$")


_RACE_TASK_REAP_TIMEOUT_S = 5.0


_SESSION_STREAM_HEARTBEAT_INTERVAL_S = 15.0


_SNAPSHOT_RUNNER_TIMEOUT_S = 2.0


_RUNNER_RELAY_READY_TIMEOUT_S = 5.0


_RUNNER_FORWARD_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)


# Event types clients post; ``/v1/info`` advertises these as ``session_event_types``.
CLIENT_SESSION_EVENT_TYPES: frozenset[str] = frozenset(ITEM_TYPE_TO_DATA_CLS.keys()) | {
    _INTERRUPT_TYPE,
    _APPROVAL_TYPE,
    _MCP_ELICITATION_TYPE,
    _COMPACT_TYPE,
    _CLEAR_TYPE,
    _STOP_SESSION_TYPE,
    _RETRY_SESSION_TYPE,
    _RUN_IN_BACKGROUND_TYPE,
    # The web posts this when the user closes its /btw side chat.
    _EXTERNAL_BTW_DISMISS_TYPE,
}


# Event types only hosts and harness forwarders post.
_RUNNER_SESSION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
        _EXTERNAL_CONVERSATION_ITEM_TYPE,
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
        _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
        _EXTERNAL_SESSION_INTERRUPTED_TYPE,
        _EXTERNAL_SESSION_SUPERSEDED_TYPE,
        _EXTERNAL_BTW_SIDECHAT_TYPE,
        _EXTERNAL_ELICITATION_RESOLVED_TYPE,
        _EXTERNAL_SESSION_STATUS_TYPE,
        _EXTERNAL_BACKGROUND_WORK_TYPE,
        _SUBAGENT_STATUS_TYPE,
        _EXTERNAL_SESSION_USAGE_TYPE,
        _EXTERNAL_PULL_REQUESTS_TYPE,
        _EXTERNAL_COMPACTION_STATUS_TYPE,
        _EXTERNAL_MCP_STARTUP_TYPE,
        _EXTERNAL_MODEL_CHANGE_TYPE,
        _EXTERNAL_MODEL_OPTIONS_TYPE,
        _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
        _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE,
        _EXTERNAL_SESSION_TITLE_TYPE,
        _EXTERNAL_SESSION_TODOS_TYPE,
        _EXTERNAL_SUBAGENT_START_TYPE,
        _EXTERNAL_ACP_SUBAGENT_START_TYPE,
        _EXTERNAL_CODEX_SUBAGENT_START_TYPE,
        _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE,
        _EXTERNAL_DEVIN_SUBAGENT_START_TYPE,
        _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE,
        _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
    }
)


_ALLOWED_EVENT_TYPES: frozenset[str] = CLIENT_SESSION_EVENT_TYPES | _RUNNER_SESSION_EVENT_TYPES


_SERVER_STREAM_EVENT_ADAPTER: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)


# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_WATCHER_TASKS: set[asyncio.Task[None]] = set()


_SESSION_TURN_END_HISTORY_LIMIT = 8
_status_intake_sequence = count(1)


_session_status_cache: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
_session_last_applied_intake: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Intake of the latest applied running or waiting edge, changed status or not, so a new
# turn that starts on a stale cached running is still seen as newer.
_session_last_running_intake: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
_session_turn_end_notifications: WorkspaceScopedCache[str, tuple[int, deque[str]]] = (
    WorkspaceScopedCache()
)
# Intake of the latest failure-label write, and a lock per session while one runs, so a
# delayed failure record can't restore labels a newer status edge already cleared.
_session_error_label_intake: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


@dataclass
class _ErrorLabelWriteLock:
    """A session's failure-label write lock, kept while any writer holds or awaits it."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    writers: int = 0


_session_error_label_locks: WorkspaceScopedCache[str, _ErrorLabelWriteLock] = (
    WorkspaceScopedCache()
)


def running_session_ids() -> list[tuple[int, str]]:
    """Snapshot this replica's running sessions across workspaces without SQL."""
    return [key for key, status in _session_status_cache.all_items() if status == "running"]


def _next_status_intake() -> int:
    """Order status intake across all sessions without reusing numbers after cleanup."""
    return next(_status_intake_sequence)


@dataclass
class _RunnerStatusProbeBackoff:
    """
    Skip window for a session's runner status probe after slow probes.

    :param skip_until: Monotonic time before which the probe is skipped.
    :param failures: Consecutive slow or failed probes; sets the next window.
    :param runner_id: Runner the slow probes were against, e.g.
        ``"runner_0123456789abcdef"``; a rebind to another runner discards
        the window.
    """

    skip_until: float
    failures: int
    runner_id: str | None


_runner_status_probe_backoff: WorkspaceScopedCache[str, _RunnerStatusProbeBackoff] = (
    WorkspaceScopedCache()
)

# The one runner status probe in flight per session; concurrent snapshots await it.
_runner_status_probe_inflight: WorkspaceScopedCache[str, asyncio.Task[str | None]] = (
    WorkspaceScopedCache()
)


_session_active_response_cache: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# Pending forwards survive response end for queued turns; idle/failure and handoff drop them.
# Bound both the pending IDs per session and the number of retained sessions.
_session_forwarded_input_ids: WorkspaceScopedCache[str, deque[str]] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=1024)
)
_session_response_opener_cache: WorkspaceScopedCache[str, tuple[str, str | None]] = (
    WorkspaceScopedCache()
)


_session_background_task_count_cache: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


# Per-shell detail behind the tally above, kept sticky in lockstep with it (see
# ``_publish_status``) so a reload/reconnect can restore it. Absent when the
# count cache is absent, or when a runner reported only the count with no detail.
_session_background_tasks_cache: WorkspaceScopedCache[str, list[BackgroundTaskInfo]] = (
    WorkspaceScopedCache()
)


# Background agents a finished claude-native turn left running, as of this
# replica's last ``waiting`` edge. Any other status edge drops the entry.
_session_background_agents_cache: WorkspaceScopedCache[str, list[BackgroundTaskInfo]] = (
    WorkspaceScopedCache()
)


# Why a running session's agent is parked on a terminal prompt, as of the last
# status edge this replica published; ``""`` when that edge was not parked.
# Absent when this replica has no edge, in which case the list reads the row.
_session_blocked_on_cache: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


_read_last_seen: WorkspaceScopedCache[str, dict[str, int]] = WorkspaceScopedCache()


_read_explicit_unread: WorkspaceScopedCache[str, set[str]] = WorkspaceScopedCache()


# Session -> viewer -> epoch-us revision: removing a session must not scan viewers.
# Revisions order updates from the user's other devices.
_read_state_revision: WorkspaceScopedCache[str, dict[str, int]] = WorkspaceScopedCache()


_interrupt_fenced_sessions: WorkspaceScopedSet[str] = WorkspaceScopedSet()
# A confirmed role Stop fences only the runner it validated; absent means every runner.
_interrupt_fence_runners: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


def _lift_interrupt_fence(session_id: str) -> None:
    """Lift a session's Stop or interrupt fence together with its runner pin."""
    _interrupt_fenced_sessions.discard(session_id)
    _interrupt_fence_runners.pop(session_id, None)


# Markers belong to one runner and expire after teardown plus disconnect grace.
# Do not evict live markers under load: each one suppresses an expected drop.
_intentional_stop_sessions: WorkspaceScopedCache[str, str] = WorkspaceScopedCache(
    lambda: cachetools.TTLCache(
        maxsize=math.inf, ttl=2 * RUNNER_LIVENESS_TTL_S, timer=lambda: time.monotonic()
    )
)


_intentional_runner_stop_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    weakref.WeakValueDictionary
)


_FENCE_EXEMPT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "response.elicitation_request",
        "response.elicitation_resolved",
    }
)


_SESSION_UPDATES_RESCAN_INTERVAL_S: float = 4.0


_SESSION_UPDATES_HEARTBEAT_INTERVAL_S: float = 30.0


_SESSION_UPDATES_MAX_WATCHED: int = 500


_SHARED_DISCOVERY_KEY = "__all__"


_session_terminal_pending_cache: WorkspaceScopedCache[str, bool] = WorkspaceScopedCache()


_session_sandbox_status_cache: WorkspaceScopedCache[str, SandboxStatus] = WorkspaceScopedCache()


_session_mcp_startup_cache: WorkspaceScopedCache[str, dict[str, McpServerStartup]] = (
    WorkspaceScopedCache()
)


_model_options_cache: WorkspaceScopedCache[str, list[dict[str, Any]]] = WorkspaceScopedCache()


_model_options_inflight: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()


# Sessions whose cached catalog should be re-fetched at the next snapshot
# that has a live runner. A stale entry still SERVES in the meantime (and
# whenever no runner is bound) so the model picker survives runner death.
_model_options_stale: WorkspaceScopedSet[str] = WorkspaceScopedSet()


_MODEL_OPTIONS_RETRY_DELAYS_S = (0.25, 0.5, 1.0, 2.0, 2.0)


# Failure holds on runner-backed catalog fetches (see
# ``_hold_model_options_after_failure``): session id -> (hold in seconds, monotonic
# time it ends). Snapshot invalidation leaves them alone, because the web invalidates
# on every snapshot read.
_model_options_failure_hold: WorkspaceScopedCache[str, tuple[float, float]] = (
    WorkspaceScopedCache()
)
_MODEL_OPTIONS_FAILURE_HOLD_S = 15.0
_MODEL_OPTIONS_FAILURE_HOLD_MAX_S = 120.0


# Strong references to fire-and-forget catalog prefetches, so a task cannot be
# garbage-collected mid-flight. Entries remove themselves when they finish.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_catalog_prefetch_tasks: set[asyncio.Task[None]] = set()


_pushed_model_options_cache: WorkspaceScopedCache[str, list[dict[str, Any]]] = (
    WorkspaceScopedCache()
)


@dataclass
class _MirroredToolCall:
    """
    Tool identity of a forwarder-mirrored ``function_call``.

    Cached by ``(session_id, call_id)`` so a later ``function_call_output`` (which
    carries only ``call_id`` + ``output``) can recover the tool it
    belongs to and correlate it to a parked permission prompt. See
    :data:`_recent_mirrored_tool_calls`.

    :param tool_name: Tool name, e.g. ``"Bash"``.
    :param tool_input: Parsed tool arguments, e.g.
        ``{"command": "ls"}``; ``{}`` when the arguments were absent or
        not a JSON object.
    :param session_id: Session the call was mirrored into, e.g.
        ``"conv_abc123"``.
    :param answered: ``True`` once the call's ``function_call_output`` has
        been seen, so a repeated result cannot resolve a prompt again.
    :param arguments_length: Length of the call's JSON ``arguments`` string, e.g.
        ``18``, so a large input is recognised without encoding it again.
    """

    tool_name: str
    tool_input: dict[str, Any]
    session_id: str = ""
    answered: bool = False
    arguments_length: int = 0


# Workspace-scoped: a native call_id can be derived from the conversation id
# (e.g. Antigravity's ``agy_call_<conversation_id>_<step>``), which collides
# across workspaces for an imported session.
_recent_mirrored_tool_calls: WorkspaceScopedCache[tuple[str, str], _MirroredToolCall] = (
    WorkspaceScopedCache(lambda: cachetools.LRUCache(maxsize=2048))
)

# A web verdict's credit waits this long for its tool result to be mirrored. An
# AskUserQuestion result follows its answer at once, but an approved Bash can
# run for minutes; a credit older than this has no result still to come.
_WEB_ANSWER_CREDIT_TTL_S = 600.0


# Most credits kept per session and tool; the oldest is dropped first.
_WEB_ANSWER_CREDITS_PER_TOOL = 16

# Largest permission hook body whose web verdict records a digested credit, so digests
# stay small on the event loop. Larger prompts record an uncertain credit instead.
_WEB_ANSWER_CREDIT_MAX_INPUT_BYTES = 64 * 1024

# Mirrored arguments are ASCII-escaped JSON: up to 6 characters per body byte, since
# the hook body leaves DEL (U+007F) as 1 byte and the mirror writes it as ``\u007f``.
_ESCAPED_ARGUMENTS_GROWTH = 6


@dataclass(frozen=True)
class _WebAnswerCredit:
    """
    One web verdict whose tool result has not been mirrored yet.

    :param tool_input_digest: SHA-256 hex of the canonical gated tool input, so
        the credit holds no file contents or commands, e.g. ``"9f86d081..."``.
        ``None`` for an input too large to digest: never spent, it only declines
        the terminal shortcut while live.
    :param recorded_at: Clock reading when the verdict settled, e.g. ``1234.5``.
    """

    tool_input_digest: str | None
    recorded_at: float


# Web-answer credits by ``(session_id, tool_name)``. Each absorbs one mirrored
# result with the same tool input, so an answered prompt's own result cannot
# settle an identical prompt that is still waiting. Bounded by size and, per
# credit, by ``_WEB_ANSWER_CREDIT_TTL_S``, and by ``_WEB_ANSWER_CREDITS_PER_TOOL``.
_web_answered_prompt_credits: WorkspaceScopedCache[tuple[str, str], list[_WebAnswerCredit]] = (
    WorkspaceScopedCache(lambda: cachetools.LRUCache(maxsize=512))
)


@dataclass(frozen=True)
class _PendingPolicyAskWrites:
    """Policy writes deferred until a relay-path tool-call ASK is approved.

    The relay / non-native tool-call gate (:func:`_evaluate_tool_call_policy`)
    parks an ASK as a runner-owned elicitation and returns ``pending`` — it
    cannot apply the deciding policy's ``state_updates`` / ``set_labels``
    inline because the approval happens later, off that request. They are
    stashed here keyed by elicitation id and applied when the matching
    ``approval`` event resolves with ``accept`` (POLICIES.md §7.2: a denied
    ASK leaves no trace). Without this, e.g. a cost-budget soft checkpoint is
    never recorded server-side, so it re-prompts on every subsequent tool
    call. The native-harness path (:func:`_hold_native_ask_gate`) parks
    server-side and applies these inline, so it does not need this.

    :param state_updates: Deferred :class:`StateUpdate` ops to apply on
        approve, or ``None``.
    :param set_labels: Deferred label writes to apply on approve, or ``None``.
    :param from_mcp: ``True`` when created by the ``/mcp`` endpoint's
        first-call ASK path. The MCP retry path applies writes
        itself, so the events handler skips write application for
        these entries to avoid double-applying non-idempotent ops
        (e.g. ``INCREMENT`` state updates for cost-budget counters).
    :param reviewed_arguments: Original MCP arguments shown for approval.
    :param transformed_arguments: Policy transform stored with that approval.
    :param mcp_call_identity: Session, tool, policy actor and credential user.
    """

    state_updates: list[StateUpdate] | None
    set_labels: dict[str, str] | None
    from_mcp: bool = False
    reviewed_task_change: bool = False
    reviewed_arguments: dict[str, Any] | None = None
    transformed_arguments: dict[str, Any] | None = None
    mcp_call_identity: tuple[str, str, str | None, str | None] | None = None


# Workspace-scoped: keyed by a harness elicitation id, which can be
# deterministic and collide across workspaces for an imported session.
_pending_policy_ask_writes: WorkspaceScopedCache[str, _PendingPolicyAskWrites] = (
    WorkspaceScopedCache(lambda: cachetools.LRUCache(maxsize=512))
)


_TURN_ACTOR_LABEL = "omnigent.turn_actor"


# Sessions whose in-flight turn's assistant output a PHASE_LLM_RESPONSE
# policy denied, mapped to the deny reason. Set by the policy-evaluate
# route when it returns the DENY (the harness only errors the turn AFTER
# the denied text already streamed and filled the relay's persistence
# buffer), consumed by the relay's terminal text flush so the buffered
# text persists as the deny sentinel instead of the denied content.
# A plain dict, NOT an evicting cache: this is an enforcement decision,
# and a silent eviction would downgrade a DENY into normal persistence.
# Leak-safety comes from lifetime, not bounding — writes are gated on an
# active relay for the session (routes_hooks), and the entry is popped at
# every consume point, on each new turn, and when the relay task ends
# (the relay's done-callback), so an entry can never outlive its relay.
_llm_response_denied_turns: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_native_ask_gate_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)

# Serializes native transcript mirrors per conversation so a retried mirror sees
# the first attempt's commit before it touches the pending-input queue.
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_native_mirror_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_policy_evaluation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


@dataclass(frozen=True)
class _RelayStatusSnapshot:
    """Saved status and diagnostics without retaining a full conversation's payloads."""

    live_status: str
    kind: str
    parent_conversation_id: str | None
    runner_id: str
    host_id: str | None
    updated_at: int
    # Mirrors an in-process sub-agent whose native parent owns its turn.
    parent_owned: bool = False


@dataclass
class _RelayHandle:
    """
    Active SSE relay task plus the runner it streams from.

    :param runner_id: Runner id the task is bound to, e.g.
        ``"runner_abc123"``. Used to detect rebinds to a
        different runner so the stale task can be replaced.
    :param task: The relay coroutine task.
    :param ready: Event set after the relay observes the runner
        stream's ready heartbeat, proving the runner-side
        no-replay subscription is registered.
    :param status_snapshot: Saved status read when adopting this binding,
        used only when live status and a fresh row are unavailable.
    :param intentional_stop_turn_ended: A terminal response arrived while the
        current stop marker was pending; reset by each Stop request.
    :param running_event_count: Running notifications observed by this relay,
        used to preserve intervening activity when a Stop is rejected.
    """

    runner_id: str
    task: asyncio.Task[None]
    ready: asyncio.Event
    status_snapshot: _RelayStatusSnapshot | None = None
    intentional_stop_turn_ended: bool = False
    running_event_count: int = 0


_runner_relay_tasks: WorkspaceScopedCache[str, _RelayHandle] = WorkspaceScopedCache()


# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_deferred_elicitation_clear_tasks: set[asyncio.Task[None]] = set()


_MODEL_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_native_popup_forward_tasks: set[asyncio.Task[None]] = set()


_SUBAGENT_FORWARD_RECONNECT_WAIT_S = 5.0


# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_managed_launch_tasks: set[asyncio.Task[None]] = set()
# The subset not yet bound to their host. Shutdown waits for these: once a
# session is bound, whichever replica its host tunnels to finishes the launch.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_unbound_managed_launch_tasks: set[asyncio.Task[Any]] = set()
# The subset server shutdown cancelled. Only these may hand their session to a host
# they started; another caller's cancel (a scheduled run's registration timeout)
# settles the launch itself.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_shutdown_cancelled_managed_launch_tasks: set[asyncio.Task[Any]] = set()
_MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S = 5.0


_RUNNER_SESSION_INIT_TIMEOUT_S = 10.0


_STOP_RUNNER_RESULT_TIMEOUT_S = 10.0


# Derived from the fork_history capability axis (see harness_capabilities). A
# harness declaring fork_history=REBUILD rebuilds its resumable session file
# from the copied items (e.g. qwen rebuilds its on-disk chat recording via
# _build_qwen_fork_recording); PREAMBLE replays prior turns as text
# (cursor/opencode, whose conversations are server-backed).
#
# The read sites match on canonicalize_harness(harness_kind), but several
# reversed "native-<x>" spellings (native-claude / native-codex / native-cursor)
# are valid harness ids that canonicalize_harness passes through UNCHANGED — so
# each canonical id must be listed alongside its reversed spelling, exactly as
# the pre-derivation literals did (see test_fork_reversed_native_spelling_carry_gating).
def _fork_history_harness_ids(behavior: ForkHistory) -> frozenset[str]:
    ids: set[str] = set()
    for harness, caps in harness_capabilities().items():
        if caps.fork_history is not behavior:
            continue
        ids.add(harness)
        # Add the reversed "native-<key>" spelling for a canonical "<key>-native"
        # id; it canonicalizes to itself for some harnesses, so membership needs it.
        if harness.endswith("-native"):
            ids.add(f"native-{harness[: -len('-native')]}")
    return frozenset(ids)


_FORK_HISTORY_NATIVE_HARNESSES: frozenset[str] = _fork_history_harness_ids(ForkHistory.REBUILD)


_CURSOR_FORK_HISTORY_HARNESSES: frozenset[str] = _fork_history_harness_ids(ForkHistory.PREAMBLE)


_DENY_SENTINEL_PREFIX = "[Denied by policy: "


def deny_sentinel(reason: str) -> str:
    """Bracket denial text without repeating an existing policy prefix."""
    if reason.startswith("Denied by policy '"):
        return f"[{reason}]"
    return f"{_DENY_SENTINEL_PREFIX}{reason}]"


COST_CONTROL_OVERRIDE_VALUES = frozenset({"on", "off"})


# Per-session subagent-routing switch. Two-state: only ``"on"`` routes
# spawns, and ``"off"`` / absent both read as Default. Creates that start
# on Smart Routing are stamped ``"on"``, so absent is never an inherit.
SUBAGENT_ROUTING_OVERRIDE_VALUES = frozenset({"on", "off"})


_CHILD_PREVIEW_LIMIT = 150


_UI_ADDED_AGENT_TITLE_PREFIX = "ui"


_UPLOAD_READ_CHUNK_BYTES: int = 1024 * 1024


# Live runner-owned model catalogs, keyed by wrapper label to route segment.
_MODEL_OPTIONS_ENDPOINT_BY_WRAPPER: dict[str, str] = {
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE: "claude-model-options",
    _CODEX_NATIVE_WRAPPER_LABEL_VALUE: "codex-model-options",
    _CURSOR_NATIVE_WRAPPER_LABEL_VALUE: "cursor-model-options",
    _KIRO_NATIVE_WRAPPER_LABEL_VALUE: "kiro-model-options",
    _DEVIN_NATIVE_WRAPPER_LABEL_VALUE: "devin-model-options",
    _OPENCODE_NATIVE_WRAPPER_LABEL_VALUE: "codex-model-options",
    # pi-native is deliberately NOT here: its catalog is PUSHED by the resident
    # extension (``external_model_options`` → ``_pushed_model_options_cache``),
    # not fetched from a runner route, so the picker works in every auth path
    # (Omnigent provider OR pi's own ``/login``) — see ``_fetch_model_options``.
}


# Runner router for the native-terminal approval popup, set once at app startup
# (see :func:`set_server_runner_router`). The tool-policy ASK gate forwards a
# ``cost_approval_popup`` control event to the bound runner from a parked-gate
# background task that carries no FastAPI request / route closure, so it reads
# the router from this module-level global via :func:`get_server_runner_router`.
_server_runner_router: RunnerRouter | None = None


def set_server_runner_router(runner_router: RunnerRouter | None) -> None:
    """Stash the runner router for the native-terminal approval popup.

    Called once from ``create_app`` so the tool-policy ASK gate
    (``_spawn_native_approval_popup_forward``) can reach the bound runner from
    background contexts that do not carry the request / route closure.

    :param runner_router: The session runner router, or ``None`` in in-process
        setups.
    :returns: None.
    """
    global _server_runner_router
    _server_runner_router = runner_router


def get_server_runner_router() -> RunnerRouter | None:
    """Return the runner router stashed by :func:`set_server_runner_router`."""
    return _server_runner_router


# Live host-tunnel registry, set once at app startup (see
# :func:`set_server_host_registry`). Asleep claude-native sessions refill
# their model catalog from the session's host (the new-session picker's
# pre-launch source) via a background task that carries no FastAPI request,
# so it reads the registry from this module-level global.
_server_host_registry: HostRegistry | None = None


def host_interactive_shells_for_request(
    host_id: str,
    *,
    host_registry: HostRegistry,
    runner_router: RunnerRouter | None,
) -> list[str]:
    """Return this replica's host shells or signal a misrouted request."""
    if (
        host_registry.get(host_id) is None
        and runner_router is not None
        and runner_router.host_is_on_another_replica(host_id)
    ):
        raise WrongReplicaError("host shell inventory is on another replica", host_id=host_id)
    return normalize_interactive_shells(host_registry.interactive_shells(host_id))


def genie_permission_turn_fields(conv: Any, *, runs_genie: bool = False) -> dict[str, str]:
    """Turn-body field with the Genie permission mode a session's launch args select.

    Sent on every turn of a Genie session, so a mode the owner changed, or a flag they
    cleared, reaches a warm runner. A turn without it, such as recovery, runs in the mode
    the runner last knew for the session.

    :param conv: The session's conversation, e.g. ``Conversation``.
    :param runs_genie: Whether the caller resolved the session's agent spec to Genie.
    :returns: ``{"genie_permission_mode": mode}`` when the session runs Genie or its args
        name a mode, else ``{}``.
    """
    from omnigent.native.permission_modes import (
        genie_permission_mode_from_launch_args,
        genie_session_permission_mode,
    )

    if conv is None or conv.harness_override not in (None, "genie"):
        return {}
    args = conv.terminal_launch_args
    if (
        conv.harness_override is None
        and not runs_genie
        and genie_permission_mode_from_launch_args(args) is None
    ):
        return {}
    return {"genie_permission_mode": genie_session_permission_mode(args)}


def set_server_host_registry(host_registry: HostRegistry | None) -> None:
    """Stash the live host registry for asleep-session catalog refills.

    Called once from ``create_app`` so ``_load_model_options_from_host``
    can reach a session's host connection from background contexts that do
    not carry the request / route closure.

    :param host_registry: The live host-tunnel registry, or ``None`` in
        setups without host tunnels.
    :returns: None.
    """
    global _server_host_registry
    _server_host_registry = host_registry


def get_server_host_registry() -> HostRegistry | None:
    """Return the registry stashed by :func:`set_server_host_registry`."""
    return _server_host_registry


__all__ = [
    "CLIENT_SESSION_EVENT_TYPES",
    "COST_CONTROL_OVERRIDE_VALUES",
    "SUBAGENT_ROUTING_OVERRIDE_VALUES",
    "_ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR",
    "_ALLOWED_EVENT_TYPES",
    "_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S",
    "_ANTIGRAVITY_NATIVE_HARNESS",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_CASCADE_ID_LABEL_KEY",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_ROLE_LABEL_KEY",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY",
    "_ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE",
    "_APPROVAL_TYPE",
    "_BROWSER_ACTION_AWAIT_S",
    "_BROWSER_ACTION_CLAIM_GRACE_S",
    "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S",
    "_BROWSER_ACTION_NO_RENDERER_RESULT",
    "_BROWSER_ACTION_TIMEOUT_RESULT",
    "_CHILD_PREVIEW_LIMIT",
    "_CLAUDE_NATIVE_DESCRIPTION_LABEL_KEY",
    "_CLAUDE_NATIVE_EDIT_TOOLS",
    "_CLAUDE_NATIVE_HARNESS",
    "_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY",
    "_CLAUDE_NATIVE_MESSAGE_TIMEOUT_S",
    "_CLAUDE_NATIVE_MODEL",
    "_CLAUDE_NATIVE_OWNER_PERMISSION_MODES",
    "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
    "_CLAUDE_NATIVE_PERMISSION_MODES",
    "_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY",
    "_CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY",
    "_CLAUDE_NATIVE_READABLE_PERMISSION_MODES",
    "_CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS",
    "_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY",
    "_CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE",
    "_CLAUDE_NATIVE_TOOL_USE_ID_LABEL_KEY",
    "_CLAUDE_NATIVE_UI_LABEL_KEY",
    "_CLAUDE_NATIVE_UI_LABEL_VALUE",
    "_CLAUDE_NATIVE_WRAPPER_LABEL_KEY",
    "_CLAUDE_NATIVE_WRAPPER_LABEL_VALUE",
    "_CLEAR_TYPE",
    "_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY",
    "_CODEX_NATIVE_COLLABORATION_MODES",
    "_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY",
    "_CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S",
    "_CODEX_NATIVE_HARNESS",
    "_CODEX_NATIVE_MODEL",
    "_CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK",
    "_CODEX_NATIVE_SUBAGENT_NICKNAME_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_PARENT_THREAD_ID_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_PROMPT_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY",
    "_CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE",
    "_CODEX_NATIVE_WRAPPER_LABEL_VALUE",
    "_COMPACT_TYPE",
    "_CURSOR_FORK_HISTORY_HARNESSES",
    "_CURSOR_NATIVE_HARNESS",
    "_CURSOR_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
    "_CURSOR_NATIVE_WRAPPER_LABEL_VALUE",
    "_DENY_SENTINEL_PREFIX",
    "_DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY",
    "_DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK",
    "_DEVIN_NATIVE_SUBAGENT_TITLE_LABEL_KEY",
    "_DEVIN_NATIVE_SUBAGENT_TOOL_USE_ID_LABEL_KEY",
    "_DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE",
    "_DEVIN_NATIVE_WRAPPER_LABEL_VALUE",
    "_EVALUATE_HOOK_ELICITATION_ID_RE",
    "_EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE",
    "_EXTERNAL_ASSISTANT_MESSAGE_TYPE",
    "_EXTERNAL_BACKGROUND_WORK_TYPE",
    "_EXTERNAL_BTW_DISMISS_TYPE",
    "_EXTERNAL_BTW_SIDECHAT_TYPE",
    "_EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE",
    "_EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE",
    "_EXTERNAL_CODEX_SUBAGENT_START_TYPE",
    "_EXTERNAL_COMPACTION_STATUS_TYPE",
    "_EXTERNAL_COMPACTION_STATUS_VALUES",
    "_EXTERNAL_CONVERSATION_ITEM_TYPE",
    "_EXTERNAL_DEVIN_SUBAGENT_START_TYPE",
    "_EXTERNAL_ELICITATION_RESOLVED_TYPE",
    "_EXTERNAL_MCP_STARTUP_STATUS_VALUES",
    "_EXTERNAL_MCP_STARTUP_TYPE",
    "_EXTERNAL_MODEL_CHANGE_TYPE",
    "_EXTERNAL_MODEL_OPTIONS_TYPE",
    "_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE",
    "_EXTERNAL_OUTPUT_TEXT_DELTA_TYPE",
    "_EXTERNAL_PERMISSION_MODE_CHANGE_TYPE",
    "_EXTERNAL_PULL_REQUESTS_TYPE",
    "_EXTERNAL_REASONING_EFFORT_CHANGE_TYPE",
    "_EXTERNAL_SESSION_INTERRUPTED_TYPE",
    "_EXTERNAL_SESSION_STATUS_TYPE",
    "_EXTERNAL_SESSION_STATUS_VALUES",
    "_EXTERNAL_SESSION_SUPERSEDED_TYPE",
    "_EXTERNAL_SESSION_TITLE_TYPE",
    "_EXTERNAL_SESSION_TODOS_TYPE",
    "_EXTERNAL_SESSION_USAGE_TYPE",
    "_EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT",
    "_EXTERNAL_SUBAGENT_START_TYPE",
    "_EXTERNAL_TOOL_OUTPUT_DELTA_TYPE",
    "_FENCE_EXEMPT_EVENT_TYPES",
    "_FORK_HISTORY_NATIVE_HARNESSES",
    "_HARNESS_ELICITATION_REPARK_GRACE_S",
    "_HARNESS_PRE_RESOLVED_ELICITATION_MAX_ENTRIES",
    "_HARNESS_PRE_RESOLVED_ELICITATION_TTL_S",
    "_HOOK_ELICITATION_ID_RE",
    "_HOST_BOUND_RUNNER_CONNECT_GRACE_S",
    "_HOST_LAUNCH_RESULT_TIMEOUT_S",
    "_HOST_RECONNECT_GRACE_S",
    "_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S",
    "_HOST_RUNNER_STATUS_TIMEOUT_S",
    "_INTERRUPT_LABEL_KEYS",
    "_INTERRUPT_TYPE",
    "_KIMI_NATIVE_HARNESS",
    "_KIRO_NATIVE_WRAPPER_LABEL_VALUE",
    "_LABEL_VALUE_MAX_LEN",
    "_LAST_CONTEXT_TOKENS_LABEL_KEY",
    "_LAST_CONTEXT_WINDOW_LABEL_KEY",
    "_LAST_TASK_ERROR_CAUSE_LABEL_KEY",
    "_LAST_TASK_ERROR_CODE_LABEL_KEY",
    "_LAST_TASK_ERROR_MESSAGE_LABEL_KEY",
    "_LAST_TASK_ERROR_REMEDIATION_LABEL_KEY",
    "_LAST_TASK_ERROR_TITLE_LABEL_KEY",
    "_MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S",
    "_MANAGED_RESUMABLE_TUNNEL_STALE_S",
    "_MANAGED_RUNNER_REPLACEMENT_WAIT_S",
    "_MAX_TERMINAL_LAUNCH_ARGS",
    "_MAX_TERMINAL_LAUNCH_ARG_LEN",
    "_MCP_ELICITATION_TYPE",
    "_MODEL_OPTIONS_ENDPOINT_BY_WRAPPER",
    "_MODEL_OPTIONS_FAILURE_HOLD_MAX_S",
    "_MODEL_OPTIONS_FAILURE_HOLD_S",
    "_MODEL_OPTIONS_RETRY_DELAYS_S",
    "_MODEL_TOKEN_KEYS",
    "_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
    "_NATIVE_POLICY_NOT_ENFORCED_CODE",
    "_NATIVE_TERMINAL_ENSURE_FAILED_CODE",
    "_NATIVE_TERMINAL_START_FAILED_CODE",
    "_OPENCODE_NATIVE_WRAPPER_LABEL_VALUE",
    "_PI_EXTENSION_UI_HOOK_TIMEOUT_S",
    "_PI_NATIVE_WRAPPER_LABEL_VALUE",
    "_RACE_TASK_REAP_TIMEOUT_S",
    "_RETRY_SESSION_TYPE",
    "_RUNNER_CLIENT_RESOLVE_ATTEMPTS",
    "_RUNNER_CLIENT_RESOLVE_RETRY_S",
    "_RUNNER_CONVICTION_POLL_S",
    "_RUNNER_FORWARD_TIMEOUT",
    "_RUNNER_RELAY_READY_TIMEOUT_S",
    "_RUNNER_SESSION_INIT_TIMEOUT_S",
    "_RUN_IN_BACKGROUND_TYPE",
    "_SERVER_STREAM_EVENT_ADAPTER",
    "_SESSION_STREAM_HEARTBEAT_INTERVAL_S",
    "_SESSION_TURN_END_HISTORY_LIMIT",
    "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S",
    "_SESSION_UPDATES_MAX_WATCHED",
    "_SESSION_UPDATES_RESCAN_INTERVAL_S",
    "_SHARED_DISCOVERY_KEY",
    "_SLASH_COMMAND_TYPE",
    "_SNAPSHOT_RUNNER_TIMEOUT_S",
    "_STOP_RUNNER_RESULT_TIMEOUT_S",
    "_STOP_SESSION_TYPE",
    "_SUBAGENT_FORWARD_RECONNECT_WAIT_S",
    "_SUBAGENT_STATUS_TYPE",
    "_TERMINAL_RESPONSE_EVENT_TYPES",
    "_TURN_ACTOR_LABEL",
    "_TURN_LEVEL_CAP_LABEL",
    "_UI_ADDED_AGENT_TITLE_PREFIX",
    "_UPLOAD_READ_CHUNK_BYTES",
    "_WATCHER_TASKS",
    "_BrowserMacChromeAction",
    "_MirroredToolCall",
    "_PendingPolicyAskWrites",
    "_RelayHandle",
    "_RelayStatusSnapshot",
    "_RunnerStatusProbeBackoff",
    "_browser_action_claim_events",
    "_browser_action_claims",
    "_browser_action_mac_chrome",
    "_browser_action_owners",
    "_browser_action_registry",
    "_catalog_prefetch_tasks",
    "_deferred_elicitation_clear_tasks",
    "_intentional_runner_stop_locks",
    "_intentional_stop_sessions",
    "_interrupt_fence_runners",
    "_interrupt_fenced_sessions",
    "_lift_interrupt_fence",
    "_llm_response_denied_turns",
    "_logger",
    "_managed_launch_tasks",
    "_model_options_cache",
    "_model_options_failure_hold",
    "_model_options_inflight",
    "_model_options_stale",
    "_native_ask_gate_locks",
    "_native_popup_forward_tasks",
    "_next_status_intake",
    "_pending_policy_ask_writes",
    "_pushed_model_options_cache",
    "_read_explicit_unread",
    "_read_last_seen",
    "_read_state_revision",
    "_recent_mirrored_tool_calls",
    "_runner_relay_tasks",
    "_runner_status_probe_backoff",
    "_runner_status_probe_inflight",
    "_server_host_registry",
    "_server_runner_router",
    "_session_active_response_cache",
    "_session_background_agents_cache",
    "_session_background_task_count_cache",
    "_session_background_tasks_cache",
    "_session_blocked_on_cache",
    "_session_error_label_intake",
    "_session_error_label_locks",
    "_session_forwarded_input_ids",
    "_session_last_applied_intake",
    "_session_mcp_startup_cache",
    "_session_response_opener_cache",
    "_session_sandbox_status_cache",
    "_session_status_cache",
    "_session_terminal_pending_cache",
    "_session_turn_end_notifications",
    "_shutdown_cancelled_managed_launch_tasks",
    "_unbound_managed_launch_tasks",
    "_web_answered_prompt_credits",
    "deny_sentinel",
    "get_server_host_registry",
    "get_server_runner_router",
    "host_interactive_shells_for_request",
    "running_session_ids",
    "set_server_host_registry",
    "set_server_runner_router",
]


# --- Facade-delegating proxies for runtime bindings patched on the router ---
#
# Tests (and callers) patch these on the historical ``sessions`` facade module,
# e.g. ``monkeypatch.setattr("...routes.sessions.get_agent_cache", fake)``. The
# sibling ``_sessions`` modules resolve the names in their OWN namespace, so a
# facade-level patch would miss them. These proxies resolve the facade attribute
# lazily on every access, so a patch on the facade is honoured everywhere the
# siblings import the name from here. Deliberately NOT in ``__all__`` or the
# facade's explicit imports, preserving its real runtime bindings.


def _sessions_facade() -> Any:
    """Return the historical ``sessions`` router module (resolved lazily)."""
    import omnigent.server.routes.sessions as facade

    return facade


class _FacadeCallable:
    """Callable that forwards to the same-named attribute on the facade."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return getattr(_sessions_facade(), self._name)(*args, **kwargs)


class _FacadeAttrProxy:
    """Attribute-access proxy forwarding to the facade's same-named object."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        return getattr(getattr(_sessions_facade(), self._name), attr)


class _FacadeValue:
    """Comparison proxy for a plain value read off the facade lazily."""

    def __init__(self, name: str) -> None:
        self._name = name

    def _value(self) -> Any:
        return getattr(_sessions_facade(), self._name)

    def __eq__(self, other: object) -> bool:
        return bool(self._value() == other)

    def __ne__(self, other: object) -> bool:
        return bool(self._value() != other)

    def __hash__(self) -> int:
        return hash(self._value())

    def __str__(self) -> str:
        return str(self._value())


get_agent_cache = _FacadeCallable("get_agent_cache")
build_policy_engine = _FacadeCallable("build_policy_engine")
get_caps = _FacadeCallable("get_caps")
session_stream = _FacadeAttrProxy("session_stream")
user_session_stream = _FacadeAttrProxy("user_session_stream")
_ELICITATION_MODE = _FacadeValue("_ELICITATION_MODE")
