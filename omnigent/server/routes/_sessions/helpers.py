"""Lower-layer helpers for the sessions routes (call-depth 0-1).

Leaf/near-leaf helpers extracted from ``sessions.py``: SSE item builders,
publishers, persistence, validation, and the runner-forward primitives.
Imports shared state/constants from ``.common``; imported by
``.orchestration`` and by the router in ``sessions.py``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.parse
import weakref
from collections import OrderedDict, deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import UTC
from functools import partial
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import click
import httpx
from fastapi import (
    HTTPException,
    Request,
)
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError, StatementError
from starlette.datastructures import UploadFile

from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.codex_approval_modes import CODEX_NATIVE_PERMISSION_VALUES
from omnigent.db.utils import generate_task_id, now_epoch_us
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import debug_event, runner_log_scope
from omnigent.entities import (
    USER_SESSION_TITLE_MAX_CHARS,
    Agent,
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    SlashCommandData,
    StoredFile,
    synthesize_conversation_title,
)
from omnigent.entities.conversation import (
    ITEM_TYPE_TO_DATA_CLS,
    RUNTIME_MESSAGE_ORIGIN,
    humanize_mention_markers,
    parse_item_data,
)
from omnigent.entities.permission import SessionPermission
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    WrongReplicaError,
    category_for_code,
    restart_on_stale_cursor,
)
from omnigent.harness_plugins import (
    ANTIGRAVITY_NATIVE_CODING_AGENT,
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
    DEVIN_NATIVE_CODING_AGENT,
    NativeCodingAgent,
)
from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
from omnigent.host.frames import RUNNER_LOG_TAIL_HEADING
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.mcp_selection import mcp_selection_revision
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.native.failure_telemetry import (
    FailureContext,
    failure_log_attributes,
    normalize_failure_context,
)
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
    native_coding_agent_for_wrapper_label,
)
from omnigent.native.permission_modes import (
    SPEC_PERMISSION_MODE_KEYS,
    created_session_launch_args,
    inherited_permission_mode,
    without_codex_permission_args,
)
from omnigent.native.session_todos import validate_session_todos
from omnigent.policies.types import EvaluationContext
from omnigent.runner.identity import (
    token_bound_runner_id,
)
from omnigent.runner.launch_failure import classify_native_turn_error, diagnose_model_unavailable
from omnigent.runner.routing import ROUTING_LABEL_KEYS, RoutedRunner, RunnerRouter
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runner.subagent_routing import ROUTING_DECISION_LABEL_KEY
from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelRegistry
from omnigent.runtime import (
    get_policy_store,
    inflight_text,
    pending_elicitations,
    pending_inputs,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.conversation_events import (
    _optional_error_text as _optional_error_text,
)
from omnigent.runtime.conversation_events import (
    assistant_text_item,
    normalized_assistant_text,
)
from omnigent.runtime.conversation_events import (
    error_item_from_event as _error_item_from_sse,
)
from omnigent.runtime.conversation_events import (
    persistent_item_from_event as _extract_persistent_item_from_sse,
)
from omnigent.runtime.conversation_events import (
    resource_item_from_event as _resource_event_item_from_sse,
)
from omnigent.runtime.conversation_events import (
    routing_item_from_event as _routing_decision_item_from_sse,
)
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.runtime.tool_output import cap_tool_output
from omnigent.server import (
    background_session_titles,
    presence,
    session_live_state,
    session_pull_requests,
    shutdown_state,
)
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.agent_session_scope import require_session_scope
from omnigent.server.auth import (
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    effective_admin,
    env_var_is_truthy,
)
from omnigent.server.background_session_titles import saved_workflow_run_title
from omnigent.server.child_questions import child_questions_turn_flag
from omnigent.server.creation_logging import record_runner_connect_wait
from omnigent.server.host_registry import (
    HostConnection,
    HostLaunchResult,
    HostRegistry,
    RunnerExitReports,
)
from omnigent.server.journal_markers import record_todo_markers
from omnigent.server.launch_resolver import (  # noqa: F401
    AUTO_HARNESS_SENTINEL,
    _derive_terminal_launch_args_from_spec,
    _spec_config_flag_explicitly_disabled,
    _spec_config_flag_explicitly_enabled,
    _spec_harness,
    _validate_terminal_launch_args,
    _validated_spec_smart_routing_harness,
    canonical_harness_override,
    require_harness_override_executor,
)
from omnigent.server.managed_hosts import (
    MANAGED_SANDBOX_LABEL_NAMESPACE,
    ManagedHostLaunch,
    ManagedLaunch,
    ManagedLaunchTracker,
    ManagedSandboxDeployment,
    RepoWorkspace,
)
from omnigent.server.request_activity import (
    SESSION_CREATED,
    SESSION_MODEL_SET,
    TURN_COMPLETED,
    AttributeValue,
    emit_request_activity,
    request_activity_enabled,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._host_worktree import CreatedWorktree
from omnigent.server.routes._session_create_validation import (
    validate_existing_host_workspace,
    validate_session_model_metadata,
)

# Shared constants, state, and small dataclasses live in the _sessions.common
# leaf module; import them here so this module and its re-exporters see the same
# objects. The mutable caches are shared by reference across the package.
# Runtime bindings that tests patch on the historical ``sessions`` facade are
# imported from common as facade-delegating proxies. They stay out of common's
# ``__all__`` and the facade's explicit re-exports, preserving its real runtime
# bindings so a facade-level monkeypatch is honoured in this module too.
from omnigent.server.routes._sessions.common import (  # noqa: F401
    _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR,
    _ACP_SUBAGENT_DESCRIPTION_LABEL_KEY,
    _ACP_SUBAGENT_ID_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_HARNESS,
    _ANTIGRAVITY_NATIVE_SUBAGENT_CASCADE_ID_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _ANTIGRAVITY_NATIVE_SUBAGENT_ROLE_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY,
    _ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _APPROVAL_TYPE,
    _CHILD_PREVIEW_LIMIT,
    _CLAUDE_NATIVE_DESCRIPTION_LABEL_KEY,
    _CLAUDE_NATIVE_EDIT_TOOLS,
    _CLAUDE_NATIVE_HARNESS,
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_OWNER_PERMISSION_MODES,
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODES,
    _CLAUDE_NATIVE_READABLE_PERMISSION_MODES,
    _CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS,
    _CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY,
    _CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _CLAUDE_NATIVE_TOOL_USE_ID_LABEL_KEY,
    _CLAUDE_NATIVE_UI_LABEL_KEY,
    _CLAUDE_NATIVE_UI_LABEL_VALUE,
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODES,
    _CODEX_NATIVE_HARNESS,
    _CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _CODEX_NATIVE_SUBAGENT_NICKNAME_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_PARENT_THREAD_ID_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_PROMPT_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _CURSOR_FORK_HISTORY_HARNESSES,
    _CURSOR_NATIVE_HARNESS,
    _DENY_SENTINEL_PREFIX,
    _DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY,
    _DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
    _DEVIN_NATIVE_SUBAGENT_TITLE_LABEL_KEY,
    _DEVIN_NATIVE_SUBAGENT_TOOL_USE_ID_LABEL_KEY,
    _DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    _ELICITATION_MODE,
    _EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT,
    _FORK_HISTORY_NATIVE_HARNESSES,
    _HOOK_ELICITATION_ID_RE,
    _HOST_LAUNCH_RESULT_TIMEOUT_S,
    _KIMI_NATIVE_HARNESS,
    _LABEL_VALUE_MAX_LEN,
    _LAST_CONTEXT_WINDOW_LABEL_KEY,
    _LAST_TASK_ERROR_AGENT_NAME_LABEL_KEY,
    _LAST_TASK_ERROR_AT_LABEL_KEY,
    _LAST_TASK_ERROR_CAUSE_LABEL_KEY,
    _LAST_TASK_ERROR_CODE_LABEL_KEY,
    _LAST_TASK_ERROR_ITEM_ID_LABEL_KEY,
    _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
    _LAST_TASK_ERROR_REMEDIATION_LABEL_KEY,
    _LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY,
    _LAST_TASK_ERROR_TITLE_LABEL_KEY,
    _MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S,
    _MAX_TERMINAL_LAUNCH_ARG_LEN,
    _MAX_TERMINAL_LAUNCH_ARGS,
    _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER,
    _MODEL_OPTIONS_FAILURE_HOLD_MAX_S,
    _MODEL_OPTIONS_FAILURE_HOLD_S,
    _MODEL_TOKEN_KEYS,
    _NATIVE_POLICY_NOT_ENFORCED_CODE,
    _NATIVE_TERMINAL_ENSURE_FAILED_CODE,
    _PI_NATIVE_WRAPPER_LABEL_VALUE,
    _RUNNER_CONVICTION_POLL_S,
    _RUNNER_FORWARD_TIMEOUT,
    _SERVER_STREAM_EVENT_ADAPTER,
    _SESSION_STREAM_HEARTBEAT_INTERVAL_S,
    _SESSION_TURN_END_HISTORY_LIMIT,
    _SHARED_DISCOVERY_KEY,
    _SLASH_COMMAND_TYPE,
    _STOP_RUNNER_RESULT_TIMEOUT_S,
    _STOP_SESSION_TYPE,
    _TURN_ACTOR_LABEL,
    _TURN_LEVEL_CAP_LABEL,
    _UI_ADDED_AGENT_TITLE_PREFIX,
    _UPLOAD_READ_CHUNK_BYTES,
    COST_CONTROL_OVERRIDE_VALUES,
    SUBAGENT_ROUTING_OVERRIDE_VALUES,
    _catalog_prefetch_tasks,
    _ErrorLabelWriteLock,
    _logger,
    _managed_launch_tasks,
    _model_options_cache,
    _model_options_failure_hold,
    _model_options_inflight,
    _model_options_stale,
    _native_ask_gate_locks,
    _next_status_intake,
    _pending_policy_ask_writes,
    _pushed_model_options_cache,
    _read_explicit_unread,
    _read_last_seen,
    _read_state_revision,
    _session_active_response_cache,
    _session_background_agents_cache,
    _session_background_task_count_cache,
    _session_background_tasks_cache,
    _session_blocked_on_cache,
    _session_error_label_intake,
    _session_error_label_locks,
    _session_forwarded_input_ids,
    _session_last_applied_intake,
    _session_last_running_intake,
    _session_mcp_startup_cache,
    _session_response_opener_cache,
    _session_sandbox_status_cache,
    _session_status_cache,
    _session_terminal_pending_cache,
    _session_turn_end_notifications,
    _shutdown_cancelled_managed_launch_tasks,
    _unbound_managed_launch_tasks,
    build_policy_engine,
    deny_sentinel,
    genie_permission_turn_fields,
    get_agent_cache,
    get_caps,
    get_server_host_registry,
    get_server_runner_router,
    session_stream,
    set_server_runner_router,
    user_session_stream,
)
from omnigent.server.runner_session_init import complete_session_init
from omnigent.server.scheduled import session_triggers
from omnigent.server.schemas import (
    BackgroundTaskInfo,
    ChildSessionSummary,
    CompletedEvent,
    CreatedSessionResponse,
    ErrorDetail,
    ErrorEvent,
    McpServerStartup,
    ModelUsage,
    NativeModelOption,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
    PolicyDeniedEvent,
    ReasoningStartedEvent,
    ReasoningTextDeltaEvent,
    ResponseObject,
    RetryErrorDetail,
    SandboxStatus,
    SessionBackgroundTasksEvent,
    SessionBtwSidechatEvent,
    SessionChildSessionUpdatedEvent,
    SessionCodexApprovalModeEvent,
    SessionCollaborationModeEvent,
    SessionCreatedEvent,
    SessionCreateMetadata,
    SessionEventInput,
    SessionGitOptions,
    SessionInputConsumedEvent,
    SessionInputConsumedPayload,
    SessionInterruptedEvent,
    SessionInterruptedPayload,
    SessionListItem,
    SessionMcpStartupEvent,
    SessionModelEvent,
    SessionModelOptionsEvent,
    SessionPermissionModeEvent,
    SessionReasoningEffortEvent,
    SessionResourceListPage,
    SessionResourcePaginatedList,
    SessionSandboxStatusEvent,
    SessionStatusEvent,
    SessionSupersededEvent,
    SessionTerminalPendingEvent,
    SessionTitleEvent,
    SessionTodosEvent,
    SupersessionReason,
    ToolOutputDeltaEvent,
)
from omnigent.server.session_instructions import (
    SessionInstructionsRead,
    current_session_skills,
    read_session_init_payload,
)
from omnigent.server.session_metadata_logging import harness_attributes
from omnigent.server.session_provenance import with_execution_source
from omnigent.server.startup_inputs import (
    ManagedStartupInputs,
    StartupInputContext,
    failed_managed_launch_reason,
)
from omnigent.spec.types import (
    AgentSpec,
    Phase,
    PolicyAction,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    MUTED_LABEL_KEY,
    PINNED_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    ConversationNotFoundError,
    NameAlreadyExistsError,
    muted_label_key,
    runner_seen_is_fresh,
)
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import Host, HostStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.session_message import LAUNCH_FAILED_MESSAGE_PREFIX
from omnigent.util.cost_plan import (
    COST_CONTROL_LABEL_NAMESPACE,
    reserved_cost_control_keys,
)
from omnigent.util.reasoning_effort import (
    EFFORT_VALUES,
    validate_effort,
)
from omnigent.util.session_lifecycle import (
    labels_with_closed_status,
    title_without_closed_marker,
)
from omnigent.version import VERSION

if TYPE_CHECKING:
    from concurrent.futures import Future

    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.server.runner_session_init import RunnerSessionInitializer
    from omnigent.session_recovery import SessionRecovery


def _codex_plan_mode_enabled(mode: str) -> bool:
    """
    Convert a validated Codex collaboration mode kind to the UI-facing flag.

    :param mode: Codex collaboration mode kind, e.g. ``"plan"`` or
        ``"default"``.
    :returns: ``True`` for Plan mode.
    """
    return mode == "plan"


def _publish_collaboration_mode(session_id: str, mode: str) -> None:
    """
    Publish the live collaboration-mode for a session.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param mode: The active collaboration mode string, e.g.
        ``"plan"`` or ``"default"``.
    :returns: None.
    """
    event = SessionCollaborationModeEvent(
        type="session.collaboration_mode",
        conversation_id=session_id,
        mode=mode,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_permission_mode(session_id: str, mode: str) -> None:
    """
    Publish the live claude-native permission mode for a session.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param mode: The active permission mode, e.g. ``"auto"``.
    :returns: None.
    """
    event = SessionPermissionModeEvent(
        type="session.permission_mode",
        conversation_id=session_id,
        permission_mode=mode,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_codex_approval_mode(session_id: str, mode: str) -> None:
    """
    Publish the live codex-native approval/sandbox mode for a session.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param mode: The active approval mode, e.g. ``"read-only"``.
    :returns: None.
    """
    event = SessionCodexApprovalModeEvent(
        type="session.codex_approval_mode",
        conversation_id=session_id,
        approval_mode=mode,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_policy_denied(session_id: str, reason: str, phase: str) -> None:
    """
    Publish a native policy-DENY signal on the session stream.

    A native harness's policy DENY is decided synchronously in the
    ``/policies/evaluate`` hook response, so nothing on the stream otherwise
    reflects that an action was blocked. This surfaces the decision as a
    positive event for observers (web UI, capability bench). Fire-and-forget.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param reason: Deny reason from the deciding policy.
    :param phase: The policy phase the DENY landed on, e.g. ``"tool_call"``.
    :returns: None.
    """
    event = PolicyDeniedEvent(
        type="response.policy_denied",
        conversation_id=session_id,
        reason=reason,
        phase=phase,
    )
    session_stream.publish(session_id, event.model_dump())


def _claude_native_permission_directories(suggestions: Any) -> list[str] | None:
    """Return complete session directory grants offered by Claude's permission hook.

    :param suggestions: Native ``permission_suggestions``; other update types are ignored.
    :returns: Exact directory spellings, or None for absent or malformed directory grants.
    """
    if not isinstance(suggestions, list):
        return None
    directories: list[str] = []
    for suggestion in suggestions:
        if not isinstance(suggestion, dict):
            return None
        if suggestion.get("type") != "addDirectories":
            continue
        offered = suggestion.get("directories")
        if (
            suggestion.get("destination") != "session"
            or not isinstance(offered, list)
            or not offered
            or any(
                not isinstance(directory, str) or not directory.strip() or "\0" in directory
                for directory in offered
            )
        ):
            return None
        directories.extend(offered)
    return directories or None


def _allow_auto_mode_eligible(tool_name: str, permission_mode: str | None) -> bool:
    """
    Whether a regular Claude permission prompt may offer a session-scoped auto-mode switch.

    Reuses the remember-ineligible set on purpose: those are exactly the
    bespoke-card tools (ExitPlanMode, AskUserQuestion) with their own
    approval flows, where a generic auto-mode button never belongs.

    :param tool_name: The gated tool from Claude's PermissionRequest payload.
    :param permission_mode: Claude's current permission mode, or None when absent.
    :returns: True for tool approvals outside planning and already-automatic modes.
    """
    return tool_name not in _CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS and permission_mode in (
        None,
        "default",
        "acceptEdits",
    )


def _allow_all_edits_eligible(tool_name: str, permission_mode: str | None) -> bool:
    """
    Whether a claude-native PermissionRequest may offer / honor the
    "Accept & allow all edits" affordance.

    Eligible for file-editing tools under a mode that still prompts,
    and for ``ExitPlanMode`` — accepting a plan with the flag is the
    plan card's "Yes, and use auto mode" option (exit plan mode AND
    switch the session into Claude's ``auto`` mode).
    Already-permissive modes (``acceptEdits`` / ``bypassPermissions``)
    do not need this mode switch; callers handle directory grants separately.
    Used at BOTH the stamp site (drives the UI button) and the verdict site (gates
    the ``setMode`` decision), so the server never honors a
    client-supplied ``allow_all_edits`` flag on a tool/mode the
    affordance was never offered for.

    :param tool_name: The gated tool from Claude's PermissionRequest
        payload, e.g. ``"Edit"`` or ``"Bash"``.
    :param permission_mode: Claude's current permission mode from the
        payload, e.g. ``"default"`` / ``"plan"`` / ``"acceptEdits"`` /
        ``None`` when absent.
    :returns: ``True`` iff the affordance applies.
    """
    return (
        tool_name in _CLAUDE_NATIVE_EDIT_TOOLS or tool_name == "ExitPlanMode"
    ) and permission_mode not in (
        "acceptEdits",
        "bypassPermissions",
    )


def _allow_remember_eligible(tool_name: str, permission_mode: str | None) -> bool:
    """
    Whether a claude-native PermissionRequest may offer / honor the
    persistent "don't ask again" affordance — a session-scoped allow
    rule for the gated tool (WebFetch domain, or tool-wide otherwise).

    This restores native Claude Code parity for NON-edit tools: the
    native TUI lets the user approve a tool/domain once and adds an
    allow rule so same-scope calls stop prompting. The web UI used to
    collapse every prompt into binary Approve/Reject and never wrote a
    rule, so e.g. each WebFetch — even same-domain github.com URLs —
    re-prompted forever.

    Eligible for any tool that ISN'T an edit tool (those take the
    ``acceptEdits`` ``setMode`` path) and isn't one of the tools with a
    bespoke card (see ``_CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS``),
    under any mode that still prompts. ``bypassPermissions`` never
    prompts (the hook doesn't even fire), so a rule there would be
    inert. Used at BOTH the stamp site (drives the UI button) and the
    verdict site (gates the ``addRules`` decision), so the server never
    honors a client-supplied ``remember`` flag on a tool/mode the
    affordance was never offered for.

    :param tool_name: The gated tool from Claude's PermissionRequest
        payload, e.g. ``"WebFetch"`` or ``"Bash"``.
    :param permission_mode: Claude's current permission mode from the
        payload, e.g. ``"default"`` / ``"plan"`` / ``"acceptEdits"`` /
        ``None`` when absent.
    :returns: ``True`` iff the affordance applies.
    """
    return (
        tool_name not in _CLAUDE_NATIVE_EDIT_TOOLS
        and tool_name not in _CLAUDE_NATIVE_REMEMBER_INELIGIBLE_TOOLS
        and permission_mode != "bypassPermissions"
    )


def _claude_native_remember_host(tool_name: str, tool_input: Any) -> str | None:
    """
    Derive the domain host that a WebFetch "don't ask again" rule should
    scope to, from the gated tool's input.

    For ``WebFetch`` the persistent rule is scoped to the request's
    host (``WebFetch(domain:<host>)`` in Claude rule syntax), so
    approving ``https://github.com/a/b`` stops prompting for
    ``https://github.com/c/d`` too — but not for other domains. Any
    other tool (or a WebFetch with a missing/unparseable URL) returns
    ``None``, which the callers treat as a tool-wide scope.

    Only ``http`` / ``https`` URLs yield a domain scope: WebFetch
    domain permissions are semantically HTTP(S)-oriented, so a
    non-HTTP scheme (``ftp://``, ``file://``, …) falls back to a
    tool-wide rule rather than persisting a ``domain:<host>`` that
    would never match a real fetch.

    :param tool_name: The gated tool from Claude's PermissionRequest
        payload.
    :param tool_input: The tool's input dict (``None``/non-dict tolerated).
    :returns: The lowercased host (no port), bracketed when it is an IPv6
        literal (``[2001:db8::1]``), or ``None`` when no domain scope
        applies.
    """
    if tool_name != "WebFetch" or not isinstance(tool_input, dict):
        return None
    url = tool_input.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = parsed.hostname
    if not host:
        return None
    # urlparse already lowercases ``hostname`` and strips the port and
    # any userinfo; lower() again makes the documented invariant explicit.
    host = host.lower()
    # urlparse strips the brackets off an IPv6 literal authority
    # (``[2001:db8::1]`` → ``2001:db8::1``), but Claude's
    # ``domain:<host>`` rule grammar is colon-delimited, so a bare
    # colon-laden IPv6 atom persists a broken/inert rule (the user
    # clicks "don't ask again" and keeps getting prompted). A registered
    # domain name can never contain a colon, so a ``:`` here is an
    # unambiguous IPv6 literal — re-bracket it so the emitted rule is
    # ``domain:[2001:db8::1]``.
    if ":" in host:
        return f"[{host}]"
    return host


def _read_state_entry(user_id: str | None, session_id: str) -> tuple[int | None, bool, int | None]:
    """
    Read the caller's read-state for one session, for embedding in the
    per-user ``GET /v1/sessions`` list items.

    :param user_id: Authenticated user id, or ``None`` in single-user mode.
    :param session_id: Session/conversation identifier.
    :returns: ``(last_seen, unread, revision)`` — the wall-clock baseline (or
        ``None`` when the user has never seen the session), the explicit-unread
        flag, and the epoch-microsecond revision of the latest write (or
        ``None`` when there is none).
    """
    key = _discovery_key(user_id)
    last_seen = _read_last_seen.get(key, {}).get(session_id)
    unread = session_id in _read_explicit_unread.get(key, set())
    revision = _read_state_revision.get(session_id, {}).get(key)
    return last_seen, unread, revision


def _set_read_state(user_id: str | None, session_id: str, last_seen: int, unread: bool) -> int:
    """
    Set the caller's read-state for one session.

    :param user_id: Authenticated user id, or ``None`` in single-user mode.
    :param session_id: Session/conversation identifier.
    :param last_seen: Wall-clock baseline in seconds.
    :param unread: Whether the session is explicitly flagged unread.
    :returns: The epoch-microsecond revision assigned to this write, strictly
        greater than the session's previous revision for this user.
    """
    key = _discovery_key(user_id)
    _read_last_seen.setdefault(key, {})[session_id] = last_seen
    revisions = _read_state_revision.setdefault(session_id, {})
    revision = max(now_epoch_us(), revisions.get(key, 0) + 1)
    revisions[key] = revision
    if unread:
        _read_explicit_unread.setdefault(key, set()).add(session_id)
    else:
        unread_set = _read_explicit_unread.get(key)
        if unread_set is not None:
            unread_set.discard(session_id)
    return revision


def _prune_session_read_state(session_id: str) -> None:
    """
    Drop a session's read-state from every user's caches.

    Called when a session leaves the default view for good — on delete, and
    on archive (archived sessions are hidden and never show the unread dot).
    This bounds the otherwise-monotonic ``_read_last_seen`` growth to live,
    non-archived sessions. Read-state is a session-level removal (the session
    is gone/archived for everyone), so it clears across all users. Unarchiving
    does NOT restore the prior state — the session reads as seen, which is the
    intended "done with it" semantics of archiving.

    :param session_id: Session/conversation identifier.
    """
    for seen in _read_last_seen.values():
        seen.pop(session_id, None)
    for unread in _read_explicit_unread.values():
        unread.discard(session_id)
    _read_state_revision.pop(session_id, None)


def _discovery_key(user_id: str | None) -> str:
    """
    Map an (optional) user id to the :mod:`user_session_stream` channel key.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode.
    :returns: ``user_id`` when set, else :data:`_SHARED_DISCOVERY_KEY`.
    """
    return user_id if user_id is not None else _SHARED_DISCOVERY_KEY


def _announce_session_added(user_id: str | None, session_id: str) -> None:
    """
    Push a ``session_added`` discovery event to a user's updates streams.

    Called after a session becomes accessible to ``user_id`` (created, forked,
    or shared) so that user's open tabs surface it without a list poll. A no-op
    when the user has no stream connected.

    :param user_id: The user the session is now accessible to (the owner on
        create/fork, the grantee on share), or ``None`` in single-user mode.
    :param session_id: The newly-accessible session id, e.g. ``"conv_abc123"``.
    """
    user_session_stream.publish(
        _discovery_key(user_id), {"type": "session_added", "session_id": session_id}
    )


async def _grant_default_public(
    app_state: Any,
    permission_store: PermissionStore | None,
    session_id: str,
    *,
    managed: bool,
    workspace: str | None,
    host_id: str | None = None,
) -> None:
    """Apply the server's default-public-sessions policy to a just-created session.

    Writes the read-only ``__public__`` grant when the admin setting covers this
    session (see :func:`new_session_starts_public`); a no-op otherwise, and in
    single-user mode (no permission store). A session bound to a server-managed
    sandbox host counts as managed even when it didn't request a new sandbox.
    """
    from omnigent.server.sharing_settings import (
        DefaultPublicSessions,
        default_public_policy,
        host_is_managed_sandbox,
        new_session_starts_public,
    )

    if permission_store is None:
        return
    if (
        not managed
        and host_id is not None
        and default_public_policy(app_state) is DefaultPublicSessions.SANDBOX
    ):
        managed = host_is_managed_sandbox(getattr(app_state, "host_registry", None), host_id)
    if not new_session_starts_public(app_state, managed=managed, workspace=workspace):
        return
    await asyncio.to_thread(permission_store.ensure_user, RESERVED_USER_PUBLIC)
    await asyncio.to_thread(permission_store.grant, RESERVED_USER_PUBLIC, session_id, LEVEL_READ)


def announce_hosts_changed(user_id: str | None) -> None:
    """
    Push a ``hosts_changed`` event to a user's session-updates streams.

    Called when a host owned by ``user_id`` connects or disconnects so the
    client invalidates its hosts cache without polling. A no-op when the user
    has no stream connected.

    :param user_id: Owner of the host that changed, or ``None`` in
        single-user mode.
    """
    user_session_stream.publish(_discovery_key(user_id), {"type": "hosts_changed"})


def announce_projects_changed(user_id: str | None) -> None:
    """
    Push a ``projects_changed`` event to a user's session-updates streams.

    Called after one of ``user_id``'s projects is created, updated (renamed,
    config change), or deleted, so that user's other connected clients refresh
    their projects cache instead of showing the stale name until a reload. A
    no-op when the user has no stream connected.

    :param user_id: Owner of the project that changed, or ``None`` in
        single-user mode.
    """
    user_session_stream.publish(_discovery_key(user_id), {"type": "projects_changed"})


def _native_ask_gate_lock(conversation_id: str, deciding_policy: str) -> asyncio.Lock:
    """
    Return the lock serializing native ASK gates for one (session, policy).

    Concurrent native tool calls that all trip the same ASKing policy must
    prompt the human once, not once each. Callers hold the returned lock
    across the entire human-approval wait and re-evaluate the policy under it;
    the first approval records a checkpoint that collapses the siblings to
    ALLOW. Get-or-create is race-free because there is no ``await`` between the
    lookup and the insert (single event loop).

    :param conversation_id: Omnigent conversation id whose ASK gate is being
        serialized, e.g. ``"conv_abc123"``. Sub-agent native tool calls
        evaluate against the parent conversation id, so they share its lock.
    :param deciding_policy: Name of the policy that produced the ASK verdict,
        e.g. ``"session_cost_guard"``. Distinct policies get distinct locks so
        their approval prompts can surface concurrently.
    :returns: A process-wide :class:`asyncio.Lock` shared by every concurrent
        caller for the same ``(conversation_id, deciding_policy)`` pair.
    """
    key = (conversation_id, deciding_policy)
    lock = _native_ask_gate_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _native_ask_gate_locks[key] = lock
    return lock


async def _poll_request_disconnect(*args: Any, **kwargs: Any) -> None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._poll_request_disconnect(*args, **kwargs)


async def _poll_request_disconnect_impl(request: Request) -> None:
    """
    Resolve once Starlette reports the client closed the connection.

    Long-poll routes that park on a verdict (e.g. the Claude-native
    ``PermissionRequest`` hook) use this to detect that the upstream
    client has hung up — Claude closes its HTTP request when its
    TUI prompt receives an answer first, and without this wait the
    handler would sit out the full timeout to notice.

    Blocks on ``request.receive()`` rather than polling
    ``request.is_disconnected()``. The poll variant runs each check
    inside a pre-cancelled anyio ``CancelScope`` (Starlette's
    non-blocking receive idiom); an external ``Task.cancel()`` that
    lands while that scope is unwinding coalesces with the scope's own
    cancellation and is swallowed with it, so the poller survives its
    cancel and the caller's race cleanup blocks on it forever.
    A blocking receive has no cancel scope in its await chain, so
    cancellation always propagates; it is also cheaper than waking
    twice a second.

    :param request: The active FastAPI :class:`Request`. By the time
        the handler parks, the route has consumed the body, so the
        next receive yields only ``http.disconnect``.
    :returns: None when the disconnect is observed. Cancellation
        propagates: callers that race this against a verdict Future
        cancel the wait once the verdict arrives.
    """
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


def _attachment_disposition(filename: str) -> str:
    """Build a safe ``Content-Disposition: attachment`` header value.

    The filename is user-controlled, so it cannot be interpolated
    into the header verbatim — a quote or newline would let the
    uploader inject header content or break parsing. We emit an
    ASCII-only ``filename`` fallback (with quotes/backslashes/control
    characters stripped) plus an RFC 5987 ``filename*`` parameter that
    percent-encodes the full UTF-8 name for modern browsers.

    :param filename: The stored, user-supplied filename.
    :returns: A ``Content-Disposition`` header value forcing download.
    """
    # ASCII fallback: drop anything outside printable ASCII and the
    # characters that are structurally significant in the header.
    ascii_name = "".join(ch for ch in filename if 0x20 <= ord(ch) < 0x7F and ch not in '"\\')
    if not ascii_name:
        ascii_name = "download"
    encoded = urllib.parse.quote(filename, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


# A file id maps to one set of bytes for the file's whole life — content is
# never rewritten in place, only deleted — so the id is a strong validator and
# the bytes can be cached indefinitely. ``private`` keeps the response out of
# shared caches, since the bytes are readable only by session members.
FILE_CONTENT_CACHE_CONTROL = "private, max-age=31536000, immutable"
# Replacement keeps a Factory file's URL, so the browser must revalidate.
FACTORY_FILE_CONTENT_CACHE_CONTROL = "private, no-cache"


def _file_content_etag(file_id: str) -> str:
    """Build the strong ``ETag`` for a stored file's content.

    :param file_id: The stored file identifier.
    :returns: A quoted entity tag value.
    """
    return f'"{file_id}"'


def _if_none_match_matches(header: str | None, etag: str) -> bool:
    """Check an ``If-None-Match`` request header against an entity tag.

    :param header: Raw ``If-None-Match`` value, or ``None`` when absent.
    :param etag: The current entity tag, quoted.
    :returns: ``True`` when the client's cached copy is still current.
    """
    if not header:
        return False
    candidates = [candidate.strip() for candidate in header.split(",")]
    if "*" in candidates:
        return True
    # Comparison is weak per RFC 9110: strip the ``W/`` prefix before matching.
    return any(candidate.removeprefix("W/") == etag for candidate in candidates)


def _stored_file_to_resource(
    session_id: str,
    stored: StoredFile,
) -> dict[str, Any]:
    """Convert a :class:`StoredFile` to a session file resource dict.

    Matches the ``session.resource`` shape with ``type: "file"``
    used by the unified inventory and the session-scoped file
    endpoints.

    :param session_id: Owning session/conversation id.
    :param stored: The stored file entity.
    :returns: JSON-serializable resource dict.
    """
    return {
        "id": stored.id,
        "object": "session.resource",
        "type": "file",
        "session_id": session_id,
        "name": stored.filename,
        "metadata": {
            "filename": stored.filename,
            "bytes": stored.bytes,
            "created_at": stored.created_at,
            "source_metadata": stored.source_metadata,
        },
    }


def _publish_and_persist_resource_event(
    session_id: str,
    event_type: str,
    resource_id: str,
    resource_type: str,
    conversation_store: ConversationStore,
    resource: dict[str, Any] | None = None,
) -> None:
    """Publish an SSE event and persist it as a conversation item.

    Emits the event on the live session stream so connected
    clients see it immediately, and appends a ``resource_event``
    conversation item so reconnecting clients discover it in the
    snapshot.

    :param session_id: Session/conversation identifier.
    :param event_type: SSE event type, e.g.
        ``"session.resource.created"``.
    :param resource_id: Opaque id of the affected resource.
    :param resource_type: Kind of resource, e.g. ``"terminal"``.
    :param conversation_store: Store for persisting the item.
    :param resource: Full resource dict for created events.
    """
    item = _publish_resource_event(session_id, event_type, resource_id, resource_type, resource)
    _persist_resource_event(session_id, item, conversation_store)


async def _publish_and_persist_resource_event_off_loop(
    session_id: str,
    event_type: str,
    resource_id: str,
    resource_type: str,
    conversation_store: ConversationStore,
    resource: dict[str, Any] | None = None,
) -> None:
    """:func:`_publish_and_persist_resource_event` with the append in a worker thread.

    The event is still published first, on the loop. The append is a synchronous
    database write, so it runs in a thread that a cancelled caller waits for.
    Parameters are those of :func:`_publish_and_persist_resource_event`.
    """
    item = _publish_resource_event(session_id, event_type, resource_id, resource_type, resource)
    await to_thread_joined(_persist_resource_event, session_id, item, conversation_store)


def _publish_resource_event(
    session_id: str,
    event_type: str,
    resource_id: str,
    resource_type: str,
    resource: dict[str, Any] | None,
) -> NewConversationItem:
    """Publish a resource SSE event; return the conversation item that records it."""
    from omnigent.entities.conversation import ResourceEventData

    sse_payload: dict[str, Any] = {"type": event_type}
    if event_type == "session.resource.created":
        sse_payload["resource"] = resource or {}
    else:
        sse_payload["resource_id"] = resource_id
        sse_payload["resource_type"] = resource_type
        sse_payload["session_id"] = session_id

    session_stream.publish(session_id, sse_payload)

    return NewConversationItem(
        type="resource_event",
        response_id=session_id,
        data=ResourceEventData(
            event_type=event_type,
            resource_id=resource_id,
            resource_type=resource_type,
            resource=resource,
        ),
    )


def _persist_resource_event(
    session_id: str, item: NewConversationItem, conversation_store: ConversationStore
) -> None:
    """Append a resource event's conversation item; a failure is logged, not raised."""
    try:
        conversation_store.append(session_id, [item])
    except (AttributeError, TypeError, ValueError, RuntimeError):
        _logger.debug(
            "Failed to persist resource event for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _structured_ask_user_question(
    tool_input: Any,
) -> dict[str, Any] | None:
    """
    Build a structured AskUserQuestion payload for the elicitation
    params extras.

    Claude's PermissionRequest payload includes the full tool_input
    when the gated tool is AskUserQuestion. Rather than relying on
    the (truncated) ``content_preview`` JSON-string, we extract the
    questions + options here and ship them as a typed structure the
    UI consumes directly.

    The returned shape is the same one the UI's
    :file:`@/lib/askUserQuestion.ts` produces from its preview
    parser — so the front-end can treat both sources uniformly.

    :param tool_input: The ``tool_input`` field from the
        PermissionRequest payload.
    :returns: ``{"questions": [...]}`` on success, or ``None`` when
        the input doesn't carry a usable AskUserQuestion shape (no
        questions, malformed options, etc.) — caller falls back to
        the binary preview-only render.
    """
    # Shared with the claude-sdk elicitation bridge, which can't import
    # server-route code; imported lazily to keep this module's import graph.
    from omnigent.server.ask_user_question import structured_ask_user_question

    return structured_ask_user_question(tool_input)


def _canonical_tool_input(tool_input: dict[str, Any] | None) -> dict[str, Any]:
    """
    Canonicalize a tool input for terminal-resolved correlation.

    The park side records an absent / non-dict input as ``None`` (a
    permission prompt whose hook payload carries no ``tool_input`` — see
    the ``_publish_and_wait_for_harness_elicitation`` call sites), while
    the mirror side normalizes the parsed transcript arguments to ``{}``
    (see :func:`_drive_terminal_resolved_elicitation`). Both mean "no
    input", so collapse them to ``{}`` before comparing — otherwise a
    no-input prompt would never match its own mirrored result (``None ==
    {}`` is ``False``) and, with no count-based fallback, would orphan
    until the hook timeout.

    :param tool_input: Parked or mirrored tool input, e.g.
        ``{"command": "ls"}``, ``{}``, or ``None``.
    :returns: The dict unchanged, or ``{}`` when it is ``None``.
    """
    return tool_input if isinstance(tool_input, dict) else {}


def _signal_terminal_resolved_harness_elicitation(*args: Any, **kwargs: Any) -> None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._signal_terminal_resolved_harness_elicitation(*args, **kwargs)


def _signal_terminal_resolved_harness_elicitation_impl(
    session_id: str,
    tool_name: str,
    tool_input: dict[str, Any] | None,
) -> None:
    """
    Resolve the parked prompt a mirrored tool result belongs to,
    ending its long-poll promptly.

    Called when the transcript forwarder mirrors a tool result
    (``function_call_output``) for a native session. A tool result is
    only written AFTER the user answered that tool's permission prompt
    in the native terminal — on accept the tool ran and produced output,
    on reject the harness records a rejection result — so its arrival is
    a reliable "the terminal already resolved this" signal.

    Correlation is by exact tool identity, never positional: a result
    resolves a parked prompt only when it has the SAME ``tool_name`` AND
    the SAME ``tool_input`` in the same session. Claude Code's
    ``PermissionRequest`` payload carries no ``tool_use_id`` (the id is
    minted only when the tool call is emitted, after the permission
    check), so ``(tool_name, tool_input)`` is the only correlation signal
    available — and both sides are unmodified JSON round-trips of the
    same input, so exact equality holds whenever they describe the same
    call (absent input and empty input both canonicalize to ``{}`` via
    :func:`_canonical_tool_input`, since the park and mirror sides spell
    "no input" differently — ``None`` vs ``{}``). A non-matching or
    ambiguous result resolves nothing; the web verdict or timeout still
    applies. Exact-only matching is what stops
    one prompt's result from clearing a different prompt: approving
    ``Bash{ls}`` in the web UI un-parks it, and mirroring its own output
    must not then clear a still-pending ``Bash{pwd}`` sibling (an
    unrelated auto-allowed same-named tool's output is harmless for the
    same reason).

    Best-effort and idempotent: a no-op when no parked prompt matches
    (e.g. the web UI already resolved it, the tool needed no permission,
    or it is an unrelated tool). Harness-agnostic by construction —
    keyed on the parked prompt's tool identity, not on a claude-native
    check — so a Codex hook that records ``tool_name`` benefits too.

    :param session_id: Omnigent conversation id whose forwarder mirrored the
        result, e.g. ``"conv_abc123"``.
    :param tool_name: Tool name the result is for, e.g. ``"Bash"``.
    :param tool_input: Tool input the result is for, e.g.
        ``{"command": "ls"}``, or ``None`` if unavailable.
    """
    candidates = [
        parked
        for parked in _harness_parked_elicitations.values()
        if parked.session_id == session_id
        and parked.tool_name == tool_name
        and not parked.resolved_elsewhere.is_set()
    ]
    if not candidates:
        return
    mirrored_input = _canonical_tool_input(tool_input)
    for parked in candidates:
        if _canonical_tool_input(parked.tool_input) == mirrored_input:
            parked.resolved_elsewhere.set()
            return
    # No exact input match. Correlation is exact-only: resolving a
    # same-named-but-different-input prompt here would clear the wrong
    # card, so leave every candidate to its own result / web verdict /
    # timeout. This branch is reached routinely and benignly — e.g. after
    # a sibling prompt was web-approved and un-parked, its mirrored output
    # finds only the still-pending different-input prompt — so it logs at
    # debug, not warning. (A genuine match failing to compare equal would
    # also land here, but is indistinguishable from the benign case inside
    # this call; both inputs are unmodified JSON round-trips, so such drift
    # is not expected.)
    _logger.debug(
        "Mirrored %s result in %s matched no parked prompt by input "
        "(%d same-named prompt(s) pending); leaving them to web verdict/timeout.",
        tool_name,
        session_id,
        len(candidates),
    )


def _client_supplied_hook_elicitation_id(
    payload: dict[str, Any],
    session_id: str,
) -> str | None:
    """
    Validate the hook client's optional re-attach elicitation id.

    The hook mints one stable id per prompt and re-sends it on every
    retry POST, so a severed wait re-parks as the SAME elicitation.
    Client-controlled, so it is constrained to the claude-hook
    namespace and may not collide with another session's parked id.

    :param payload: Parsed PermissionRequest hook body. Reads the
        optional ``_omnigent_elicitation_id`` key.
    :param session_id: Session the hook call is for, e.g.
        ``"conv_abc123"``.
    :returns: The validated id, or ``None`` when the client supplied
        none (the wait mints a random id as before).
    :raises OmnigentError: 400 when the id is malformed or is
        currently parked by a different session.
    """
    raw = payload.get("_omnigent_elicitation_id")
    if raw is None:
        return None
    if not isinstance(raw, str) or not _HOOK_ELICITATION_ID_RE.fullmatch(raw):
        raise OmnigentError(
            "PermissionRequest hook '_omnigent_elicitation_id' must match "
            "'elicit_<harness>_' + 32 hex chars.",
            code=ErrorCode.INVALID_INPUT,
        )
    owner = _harness_elicitation_owners.get(raw)
    if owner is not None and owner != session_id:
        raise OmnigentError(
            "Elicitation id belongs to a different session.",
            code=ErrorCode.INVALID_INPUT,
        )
    return raw


def _refuse_foreign_harness_elicitation(elicitation_id: str, session_id: str) -> None:
    """
    Refuse a hook call whose ``elicitation_id`` another session has pending.

    Called by the shared harness wait before it registers the id, so every hook
    route that passes a caller-chosen id is covered. Re-parking under the same
    session is allowed.

    :param elicitation_id: The id the call would park, e.g. ``"elicit_agy_" + 32 hex``.
    :param session_id: The calling session, e.g. ``"conv_abc123"``.
    :raises OmnigentError: 400 when another session owns the id.
    """
    owner = _harness_elicitation_owners.get(elicitation_id)
    if owner is None or owner == session_id:
        return
    _logger.warning(
        "Harness elicitation hook for session %s named elicitation_id %r pending for session %s",
        session_id,
        elicitation_id,
        owner,
    )
    raise OmnigentError(
        "Hook 'elicitation_id' is pending for another session.",
        code=ErrorCode.INVALID_INPUT,
    )


#: The Claude permission hook mints this id from 128 random bits for each prompt
#: and re-sends it only for that prompt, so a verdict stored under it answers it.
_PER_PROMPT_ELICITATION_ID_RE = re.compile(r"^elicit_claude_[0-9a-f]{32}$")
#: How long such a verdict stays adoptable without a fingerprint; a held poll
#: cut by a stopping server re-parks within seconds.
_UNFINGERPRINTED_VERDICT_MAX_AGE_S = 30.0


def _verdict_proven_for_re_park(
    tombstone: _PreResolvedHarnessElicitation,
    elicitation_id: str,
    request_fingerprint: str | None,
) -> bool:
    """
    Whether a stored web verdict provably answers the re-parking prompt.

    Equal fingerprints prove it. A server that never saw the prompt, because
    the server holding it stopped, stores the verdict without a fingerprint;
    a per-prompt id re-parked soon after still proves it, since no other
    question carries that id.

    :param tombstone: Verdict-carrying tombstone being consumed.
    :param elicitation_id: The re-parking hook's id, e.g.
        ``"elicit_claude_0f3a..."``.
    :param request_fingerprint: Digest of the re-park's request params.
    :returns: ``True`` when the verdict may be handed to the re-park.
    """
    if tombstone.request_fingerprint is not None:
        return request_fingerprint == tombstone.request_fingerprint
    return (
        _PER_PROMPT_ELICITATION_ID_RE.fullmatch(elicitation_id) is not None
        and time.time() - tombstone.created_at <= _UNFINGERPRINTED_VERDICT_MAX_AGE_S
    )


def _consume_pre_resolved_harness_elicitation(
    session_id: str,
    elicitation_id: str,
    request_fingerprint: str | None = None,
) -> _PreResolvedHarnessElicitation | None:
    """
    Retrieve a resolution that arrived before the hook wait registered.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Harness elicitation id, e.g.
        ``"elicit_codex_abc123"``.
    :param request_fingerprint: Digest of the consuming re-park's request
        params, e.g. a sha256 hex string. A verdict-carrying tombstone
        is adopted ONLY on a proven same-question match: equal
        fingerprints, or no tombstone fingerprint for a per-prompt
        Claude hook id within a short window (see
        :func:`_verdict_proven_for_re_park`). Anything else fails
        closed — the tombstone is dropped and the prompt is
        re-published — so a stale approval can never gate a DIFFERENT
        question that reused this id. Terminal-side tombstones
        (``result is None``) skip the check: adopting one only
        fail-asks, and their producer has no params to fingerprint.
    Claude's unique per-prompt ids retain a matching tombstone until expiry
    so multiple lost replies recover the same verdict; other ids consume it.

    :returns: The tombstone when one matched this session
        (its ``result`` carries the web verdict to honor, or ``None``
        for a terminal-side resolution), or ``None`` when nothing was
        pre-resolved.
    """
    _prune_pre_resolved_harness_elicitations()
    tombstone = _harness_pre_resolved_elicitations.pop(elicitation_id, None)
    if tombstone is None:
        return None
    if tombstone.session_id != session_id:
        _harness_pre_resolved_elicitations[elicitation_id] = tombstone
        return None
    if tombstone.result is not None and not _verdict_proven_for_re_park(
        tombstone, elicitation_id, request_fingerprint
    ):
        # A verdict is replayed only on a proven same-question match.
        # A differing fingerprint means the id was reused by a LATER,
        # different question; an unproven match (e.g. the gap path found
        # no valid pending prompt to digest, for an id that can recur)
        # fails closed too: drop the tombstone and let the new prompt be
        # published — the safe cost is one re-ask, never a stale
        # approval gating a new question.
        return None
    # Parent verdicts remain provisional until runner delivery commits the claim.
    if tombstone.question_claim is not None:
        _harness_pre_resolved_elicitations[elicitation_id] = tombstone
        return None
    # A Claude hook mints a unique ID for each prompt. Keep its original
    # verdict through multiple lost replies without extending its lifetime.
    if _PER_PROMPT_ELICITATION_ID_RE.fullmatch(elicitation_id):
        _harness_pre_resolved_elicitations[elicitation_id] = tombstone
    return tombstone


def _prune_pre_resolved_harness_elicitations(now: float | None = None) -> None:
    """
    Prune stale or excess pre-resolved harness elicitation tombstones.

    :param now: Optional wall-clock timestamp from ``time.time()``,
        e.g. ``1710000000.0``. ``None`` reads the current time.
    :returns: None.
    """
    if not _harness_pre_resolved_elicitations:
        return
    # Resolve limits through the facade so a test's monkeypatch of these
    # constants is honored here.
    from omnigent.server.routes import sessions as _facade

    now = time.time() if now is None else now
    expired = [
        elicitation_id
        for elicitation_id, tombstone in _harness_pre_resolved_elicitations.items()
        if now - tombstone.created_at > _facade._HARNESS_PRE_RESOLVED_ELICITATION_TTL_S
    ]
    for elicitation_id in expired:
        _harness_pre_resolved_elicitations.pop(elicitation_id, None)
    overflow = (
        len(_harness_pre_resolved_elicitations)
        - _facade._HARNESS_PRE_RESOLVED_ELICITATION_MAX_ENTRIES
    )
    if overflow <= 0:
        return
    oldest = sorted(
        _harness_pre_resolved_elicitations.items(),
        key=lambda item: item[1].created_at,
    )[:overflow]
    for elicitation_id, _tombstone in oldest:
        _harness_pre_resolved_elicitations.pop(elicitation_id, None)


def _signal_harness_elicitation_resolved_by_id(
    session_id: str,
    elicitation_id: str,
) -> None:
    """
    Resolve or pre-resolve one parked harness elicitation by id.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Harness elicitation id, e.g.
        ``"elicit_codex_abc123"``.
    :returns: None.
    :raises OmnigentError: If the id is malformed or belongs to a
        different session.
    """
    if not elicitation_id:
        raise OmnigentError(
            "external_elicitation_resolved requires data.elicitation_id.",
            code=ErrorCode.INVALID_INPUT,
        )
    owner = _harness_elicitation_owners.get(elicitation_id)
    if owner is not None and owner != session_id:
        raise OmnigentError(
            "Elicitation does not belong to this session.",
            code=ErrorCode.INVALID_INPUT,
        )
    _prune_pre_resolved_harness_elicitations()
    parked = _harness_parked_elicitations.get(elicitation_id)
    if parked is None:
        _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
            session_id=session_id,
            created_at=time.time(),
        )
        _prune_pre_resolved_harness_elicitations()
        return
    parked.resolved_elsewhere.set()


def _format_sse(event_type: str, data: dict[str, Any]) -> str:
    """
    Format an SSE event string for the wire.

    :param event_type: SSE event name, e.g.
        ``"response.output_text.delta"``.
    :param data: The event payload dict.
    :returns: A formatted SSE message string ending in two newlines.
    """
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


class _SharedSseEncodings:
    """The SSE wire form of recently streamed events, shared by their viewers.

    ``session_stream.publish`` hands every subscriber of a session the same
    event dict, so without this each viewer's stream validated and JSON-encoded
    the same event again on the event loop: a large item cost milliseconds per
    megabyte per viewer. Entries are keyed by the event object's identity and
    keep the event alive, so an id can't be reused while its entry is cached.
    Viewers already share the published dict, so it isn't changed after
    publish. Bounded by entry count and by the size of
    the cached strings, oldest first; a miss just encodes again. Only the event
    loop uses it.
    """

    def __init__(self, *, max_entries: int, max_chars: int) -> None:
        self._max_entries = max_entries
        self._max_chars = max_chars
        self._chars = 0
        self._entries: OrderedDict[tuple[int, bool], tuple[dict[str, Any], str]] = OrderedDict()

    def encode(
        self, event: dict[str, Any], event_type: str, *, without_bound_device: bool = False
    ) -> str:
        """Validate and format *event* once; return the cached string after that.

        :param event: A published session-stream event dict.
        :param event_type: Its ``type``.
        :param without_bound_device: Encode the view of a browser action for viewers who
            don't own the session, without its bound desktop. A browser action naming a
            device is encoded once, without it; the owner's view swaps in just the device.
        :returns: The SSE message for the wire, as :func:`_format_sse` writes it.
        """
        device = event.get("bound_device") if event_type == "browser.action_request" else None
        if device is None:
            return self._cached(event, False, lambda: self._format(event, event_type))
        redacted = self._cached(
            event, True, lambda: self._format(event, event_type, bound_device=None)
        )
        if without_bound_device:
            return redacted
        return self._cached(
            event,
            False,
            lambda: _with_bound_device(redacted, device) or self._format(event, event_type),
        )

    @staticmethod
    def _format(event: dict[str, Any], event_type: str, **overrides: Any) -> str:
        payload = _SERVER_STREAM_EVENT_ADAPTER.validate_python(event).model_dump()
        payload.update(overrides)
        return _format_sse(event_type, payload)

    def _cached(self, event: dict[str, Any], variant: bool, build: Callable[[], str]) -> str:
        key = (id(event), variant)
        entry = self._entries.get(key)
        if entry is not None and entry[0] is event:
            return entry[1]
        wire = build()
        if len(wire) <= self._max_chars:
            if entry is not None:
                self._chars -= len(self._entries.pop(key)[1])
            self._entries[key] = (event, wire)
            self._chars += len(wire)
            while len(self._entries) > self._max_entries or self._chars > self._max_chars:
                self._chars -= len(self._entries.popitem(last=False)[1][1])
        return wire


# ``bound_device`` is the browser action's last field, so its device-free encoding ends
# with this, and the owner's view replaces only it.
_UNBOUND_DEVICE_SUFFIX: Final[str] = '"bound_device": null}\n\n'


def _with_bound_device(redacted: str, device: str) -> str | None:
    """The owner's encoding of a browser action, from the one without its device;
    ``None`` if that encoding doesn't end with the field."""
    if not redacted.endswith(_UNBOUND_DEVICE_SUFFIX):
        return None
    return redacted[: -len(_UNBOUND_DEVICE_SUFFIX)] + f'"bound_device": {json.dumps(device)}}}\n\n'


_shared_sse_encodings = _SharedSseEncodings(max_entries=256, max_chars=64 * 1024 * 1024)


def tunnel_is_local(conv: Conversation, host_registry: HostRegistry | None) -> bool:
    """
    Whether this replica holds the session's runner or host tunnel.

    :param conv: The session, e.g. one listed by ``GET /v1/sessions``.
    :param host_registry: This replica's host registry, or ``None``.
    :returns: ``True`` when the session's runner is online here or its host is
        registered here.
    """
    from omnigent.runtime import get_runner_router

    routing = get_runner_router()
    if (
        conv.runner_id is not None
        and routing is not None
        and routing.runner_is_online(conv.runner_id)
    ):
        return True
    return (
        conv.host_id is not None
        and host_registry is not None
        and host_registry.get(conv.host_id) is not None
    )


def _permission_level_from_grants(
    user_id: str | None,
    grants: list[SessionPermission],
    is_admin: bool,
) -> int | None:
    """
    Derive a user's permission level from a pre-fetched list of grants.

    Mirrors :func:`omnigent.server.routes._auth_helpers._get_permission_level_sync`
    but operates on grants already held in memory so callers can batch the
    permission-store query across many sessions at once.

    :param user_id: The authenticated user, or ``None`` for unauthenticated
        requests, e.g. ``"alice@example.com"``.
    :param grants: All grants for the session, as returned by
        ``permission_store.list_for_sessions()[conv_id]``.
    :param is_admin: Whether the user holds the admin flag.  Pass the result
        of a single ``permission_store.is_admin(user_id)`` call made once
        for the whole page rather than repeating it per session.
    :returns: Numeric level (1–4), or ``None`` when permissions are disabled
        or the user is unauthenticated.
    """
    if user_id is None:
        return None
    if effective_admin(is_admin):
        return LEVEL_OWNER
    user_grant = next((g for g in grants if g.user_id == user_id), None)
    if user_grant is not None:
        return user_grant.level
    public_grant = next((g for g in grants if g.user_id == RESERVED_USER_PUBLIC), None)
    if public_grant is not None:
        return public_grant.level
    return None


def _owner_from_grants(grants: list[SessionPermission]) -> str | None:
    """
    Find the session owner from a pre-fetched list of grants.

    Mirrors :func:`omnigent.server.routes._auth_helpers.get_session_owner_id`
    but operates on grants already held in memory so callers can batch the
    permission-store query across many sessions at once.

    :param grants: All grants for the session, as returned by
        ``permission_store.list_for_sessions()[conv_id]``.
    :returns: The ``user_id`` of the first grant whose level is at least
        :data:`LEVEL_OWNER`, or ``None`` if no such grant exists.
    """
    return next((g.user_id for g in grants if g.level >= LEVEL_OWNER), None)


def _session_status_from_cache(
    conversation_id: str,
    db_status: str | None = None,
) -> Literal["idle", "running", "failed"]:
    """
    Map the relay-fed status cache value to a list-item status.

    The cache stores the fine-grained relay status (``"running"``,
    ``"waiting"``, ``"failed"``, ``"idle"``); the list-item shape
    collapses ``"running"``/``"waiting"`` to ``"running"``. A cache
    miss falls back to *db_status* — the row value the tunnel-holding
    replica persisted (``omnigent_conversation_metadata.live_status``) — so a replica
    that does NOT hold this session's runner tunnel still serves the
    real status. No cache entry and no row value presents as ``"idle"``.

    :param conversation_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param db_status: ``Conversation.live_status`` when the caller has
        the row, else ``None``.
    :returns: One of ``"idle"``, ``"running"``, ``"failed"``.
    """
    cached = _session_status_cache.get(conversation_id)
    if cached is None:
        cached = db_status
    if cached in ("running", "waiting"):
        return "running"
    if cached == "failed":
        return "failed"
    return "idle"


def _session_status_with_child_rollup(
    conversation_id: str,
    child_session_ids: list[str],
    db_status: str | None = None,
) -> Literal["idle", "running", "failed"]:
    """
    Map a session's cached status plus direct child activity to list status.

    A parent session should read as ``"running"`` in the sidebar while any
    direct sub-agent child is still ``"running"`` or ``"waiting"``, even if
    the parent runner has already gone idle. This keeps every sidebar row
    honest without mounting a child-session query for each row.

    :param conversation_id: Parent session/conversation identifier,
        e.g. ``"conv_parent123"``.
    :param child_session_ids: Direct sub-agent child conversation ids,
        e.g. ``["conv_child1", "conv_child2"]``.
    :param db_status: The row's persisted ``live_status``, used when the
        local cache has no entry (this replica doesn't hold the runner
        tunnel). The child rollup below stays cache-only — a wrong-pod
        miss there just skips the parent's roll-up spinner, best-effort.
    :returns: One of ``"idle"``, ``"running"``, ``"failed"`` for the
        session-list row.
    """
    own_status = _session_status_from_cache(conversation_id, db_status)
    if own_status == "running":
        return "running"
    # Background shells outliving a turn do NOT make the row's status running:
    # the session takes a new message immediately. The row reports them in its
    # separate ``background_work_running`` field instead.
    if any(
        _session_status_cache.get(child_id) in ("running", "waiting")
        for child_id in child_session_ids
    ):
        return "running"
    return own_status


def _set_background_work_running(
    session_id: str,
    running: bool,
    *,
    runner_id: str | None = None,
    handoffs: int | None = None,
    reported_at: int | None = None,
) -> Future[Any] | None:
    """
    Record whether a session's background shells outlive its ended turn.

    The runner reports this from Claude's status file. The session list shows
    such a session as working; its turn status is left alone, so a new message
    still sends immediately. Every replica's list reads the stored row.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param running: ``True`` while a background shell outlives the turn.
    :param runner_id: The reporting runner, when known; the stored flag is
        written only while the session is still bound to it.
    :param handoffs: ``session_live_state.handoff_count`` when the report arrived;
        the stored write is skipped if the session was handed off since.
    :param reported_at: When the runner decided *running*, in its epoch
        nanoseconds; a report older than the stored one is not written.
    :returns: Future of ``True`` once the write ran, or ``None`` without a store.
    """
    return session_live_state.persist_background_work_running(
        session_id, running, runner_id=runner_id, handoffs=handoffs, reported_at=reported_at
    )


def _store_background_task_tally(
    session_id: str, count: int, tasks: list[BackgroundTaskInfo] | None
) -> None:
    """
    Keep a session's background-task tally for snapshots; ``0`` drops it.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param count: Background tasks still running, e.g. ``1``.
    :param tasks: Detail for each counted task, or ``None`` when the runner
        sent none.
    """
    if count > 0:
        _session_background_task_count_cache[session_id] = count
        _session_background_tasks_cache[session_id] = tasks or []
    else:
        _session_background_task_count_cache.pop(session_id, None)
        _session_background_tasks_cache.pop(session_id, None)


def _set_background_tasks(
    session_id: str, count: int, tasks: list[BackgroundTaskInfo] | None
) -> None:
    """
    Record and publish background tasks a runner listed between turns.

    The composer shows them the same way as the shells on Claude's status edges.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param count: Background tasks still running, e.g. ``1``; ``0`` clears them.
    :param tasks: Detail for each counted task, e.g. its command.
    """
    _store_background_task_tally(session_id, count, tasks)
    event = SessionBackgroundTasksEvent(
        type="session.background_tasks",
        conversation_id=session_id,
        background_task_count=count,
        background_tasks=(tasks or []) if count > 0 else [],
    )
    session_stream.publish(session_id, event.model_dump())


# Longest parked reason kept for the session list; the live stream carries it whole.
_BLOCKED_ON_LIST_MAX_CHARS = 128


def _set_blocked_on(session_id: str, blocked_on: str | None) -> None:
    """
    Record why a session's agent is parked on a terminal prompt, if it is.

    Called for every published status edge: an edge without a reason means
    the session is no longer parked. The session list shows a parked session
    as needing input even when no web card exists for the prompt.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param blocked_on: The edge's reason, e.g. ``"permission prompt"``, or ``None``.
    """
    reason = blocked_on[:_BLOCKED_ON_LIST_MAX_CHARS] if blocked_on else ""
    _session_blocked_on_cache[session_id] = reason
    session_live_state.persist_blocked_on(session_id, reason or None)


def _blocked_on_for(conversation_id: str, db_value: str | None) -> str | None:
    """
    Return the session-list ``blocked_on`` value for one session.

    :param conversation_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param db_value: The row's persisted reason, used when this replica has
        published no status edge for the session.
    :returns: Why the session's agent is parked on a terminal prompt, or ``None``.
    """
    cached = _session_blocked_on_cache.get(conversation_id)
    if cached is not None:
        return cached or None
    return db_value or None


async def _collect_descendant_conversation_ids(
    conversation_store: ConversationStore,
    root_id: str,
) -> list[str]:
    """
    Return every sub-agent descendant of ``root_id``, at any depth.

    Walks the tree one level at a time (child, grandchild, and so on),
    batching each level into a single ``list_child_conversation_ids_by_parent``
    call so an N-level tree costs N queries rather than one per node.

    :param conversation_store: Store for child-id lookup.
    :param root_id: Root session/conversation identifier.
    :returns: Descendant ids in breadth-first order. Empty if ``root_id``
        has no sub-agent descendants.
    """
    descendant_ids: list[str] = []
    seen = {root_id}
    frontier = [root_id]
    while frontier:
        child_ids_map = await asyncio.to_thread(
            conversation_store.list_child_conversation_ids_by_parent,
            frontier,
        )
        next_frontier: list[str] = []
        for parent_id in frontier:
            for child_id in child_ids_map.get(parent_id, []):
                if child_id not in seen:
                    seen.add(child_id)
                    descendant_ids.append(child_id)
                    next_frontier.append(child_id)
        frontier = next_frontier
    return descendant_ids


_DESCENDANT_PAGE_SIZE = 128
_SESSION_FILE_DELETE_BATCH_SIZE = 100


async def _collect_descendant_conversation_ids_paged(
    conversation_store: ConversationStore,
    root_id: str,
) -> list[str]:
    """
    Return every sub-agent descendant of ``root_id`` that can be listed,
    reading each parent's children in bounded pages.

    A parent whose children can't be listed is logged and skipped; the
    descendants already found and the rest of the tree are kept.

    :param conversation_store: Store for child-id lookup.
    :param root_id: Root session/conversation identifier.
    :returns: Descendant ids in breadth-first order.
    """
    descendant_ids: list[str] = []
    seen = {root_id}
    frontier = [root_id]
    while frontier:
        next_frontier: list[str] = []
        for parent_id in frontier:
            after: tuple[int, str] | None = None
            while True:
                try:
                    page = await asyncio.to_thread(
                        conversation_store.list_child_conversation_ids_page,
                        parent_id,
                        after=after,
                        limit=_DESCENDANT_PAGE_SIZE,
                    )
                except Exception as exc:  # noqa: BLE001
                    _logger.warning(
                        "Failed to list the sub-agents of session %s for file cleanup: %s",
                        parent_id,
                        type(exc).__name__,
                    )
                    break
                for child_id, _created_at in page:
                    if child_id not in seen:
                        seen.add(child_id)
                        descendant_ids.append(child_id)
                        next_frontier.append(child_id)
                if len(page) < _DESCENDANT_PAGE_SIZE:
                    break
                last_id, last_created_at = page[-1]
                after = (last_created_at, last_id)
        frontier = next_frontier
    return descendant_ids


async def _delete_one_session_files(
    file_store: FileStore,
    artifact_store: ArtifactStore,
    owner_id: str,
    *,
    deleting_session_id: str,
) -> tuple[int, int]:
    """
    Delete one session's file rows in bounded batches, then its unshared blobs.

    Blobs are checked only once the session's rows are gone, so no check
    scans them. A row-deletion failure propagates after the blobs of the rows
    already deleted are handled; a blob that can't be checked or deleted is
    logged and skipped.

    :param file_store: Store of the session's file rows.
    :param artifact_store: Store of the file bytes.
    :param owner_id: The session whose files go, e.g. ``"conv_abc123"``.
    :param deleting_session_id: The session being deleted, for log lines.
    :returns: How many orphaned blobs were attempted, and how many failed.
    """
    blob_keys: set[str] = set()
    failure: Exception | None = None
    try:
        while True:
            deleted, batch_blob_keys = await asyncio.to_thread(
                file_store.delete_session_files_batch,
                owner_id,
                limit=_SESSION_FILE_DELETE_BATCH_SIZE,
            )
            blob_keys.update(batch_blob_keys)
            if deleted < _SESSION_FILE_DELETE_BATCH_SIZE:
                break
    except Exception as exc:  # noqa: BLE001
        failure = exc
    attempted_blob_count = 0
    failed_blob_count = 0
    for blob_key in sorted(blob_keys):
        try:
            orphaned = await asyncio.to_thread(file_store.is_blob_key_orphaned, blob_key)
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "Failed to check attachment blob %s for session %s: %s",
                blob_key,
                deleting_session_id,
                type(exc).__name__,
            )
            continue
        if not orphaned:
            continue
        attempted_blob_count += 1
        try:
            await asyncio.to_thread(artifact_store.delete, blob_key)
        except Exception as exc:  # noqa: BLE001
            failed_blob_count += 1
            _logger.warning(
                "Failed to delete attachment blob %s for session %s: %s",
                blob_key,
                deleting_session_id,
                type(exc).__name__,
            )
    if failure is not None:
        raise failure
    return attempted_blob_count, failed_blob_count


async def _delete_session_tree_files(
    conversation_store: ConversationStore,
    file_store: FileStore,
    artifact_store: ArtifactStore,
    session_id: str,
) -> None:
    """
    Delete the files of *session_id* and every sub-agent under it, before the
    subtree itself is deleted.

    Each session's rows go in bounded batches, then its blobs no other row
    still uses, so a blob a fork shares survives. A failure deleting the
    session's own rows propagates, so the caller keeps the session for a
    retry; a sub-agent's failure, or a blob's, is logged.

    :param conversation_store: Store for the sub-agent lookup.
    :param file_store: Store of the sessions' file rows.
    :param artifact_store: Store of the file bytes.
    :param session_id: The session being deleted, e.g. ``"conv_abc123"``.
    :raises Exception: Whatever the file store raised for the session's own rows.
    """
    descendant_ids = await _collect_descendant_conversation_ids_paged(
        conversation_store, session_id
    )
    attempted_blob_count, failed_blob_count = await _delete_one_session_files(
        file_store, artifact_store, session_id, deleting_session_id=session_id
    )
    for owner_id in descendant_ids:
        try:
            attempted, failed = await _delete_one_session_files(
                file_store, artifact_store, owner_id, deleting_session_id=session_id
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "Failed to delete the file rows of session %s while deleting %s: %s",
                owner_id,
                session_id,
                type(exc).__name__,
            )
            continue
        attempted_blob_count += attempted
        failed_blob_count += failed
    if failed_blob_count:
        _logger.warning(
            "Session %s deleted with %d of %d attachment blobs left behind",
            session_id,
            failed_blob_count,
            attempted_blob_count,
        )


@dataclass(frozen=True)
class SessionLiveness:
    """
    The two honest liveness signals for a single session.

    Returned (keyed by session id) by the server's
    ``_bulk_session_liveness`` / ``_session_liveness`` lookups and
    consumed by the list-item builder, the ``WS /v1/sessions/updates``
    stream, the single-session ``SessionResponse`` snapshot, and
    ``GET /health``. Splitting the old single conflated boolean into
    two fields lets the open-session view distinguish "runner stopped
    but host can relaunch — just send a message" from "host offline —
    reconnect / fork".

    :param runner_online: Strict runner reachability — ``True`` iff a
        runner tunnel is currently registered for this session. This
        is the sole reachability signal: it does **not** fold in
        host-relaunch optimism (a dead runner on a live host reads
        ``False`` here, not ``True``). A session with no runner
        binding (in-process executor / not yet dispatched) reads
        ``True``.
    :param host_online: Whether the session's host tunnel is live
        (status online and fresh within ``HOST_LIVENESS_TTL_S``).
        ``True`` when the session's ``host_id`` is in the online-hosts
        set, ``False`` when a ``host_id`` is set but not online, and
        ``None`` when the session has no ``host_id`` (CLI / local).
        Used only to choose what the open view shows when
        ``runner_online`` is ``False``; never participates in the
        reachability decision.
    :param host_version: Version string from the bound host's
        ``host.hello`` frame, e.g. ``"0.1.0"`` — surfaced in the
        session info popover. ``None`` when the session has no host
        binding, the host is offline, or its version isn't resolvable
        on this replica (the version lives in the in-memory host
        registry, not the hosts table, so a host connected to another
        replica reads ``None`` here).
    """

    runner_online: bool
    host_online: bool | None
    host_version: str | None = None


def runner_tunnel_is_up(
    runner_id: str | None,
    runner_last_seen: int | None,
    tunnel_registry: Any,
    *,
    now: int | None = None,
) -> bool:
    """Whether a bound runner's tunnel is registered here or fresh on the row.

    The strict ``runner_online`` signal of :class:`SessionLiveness`.

    :param runner_id: The session's runner binding, or ``None`` when unbound.
    :param runner_last_seen: The row's ``runner_last_seen`` stamp, epoch seconds.
    :param tunnel_registry: This replica's runner tunnel registry.
    :param now: Epoch seconds to judge freshness against; defaults to now.
    :returns: ``True`` when a runner is bound and its tunnel is up.
    """
    if runner_id is None:
        return False
    if tunnel_registry.get(runner_id) is not None:
        return True
    # Another replica may hold the tunnel: it stamps ``runner_last_seen`` on
    # connect and a periodic sweep, and clears it on graceful disconnect. An
    # ungraceful death goes stale and self-corrects after the TTL.
    return runner_seen_is_fresh(runner_last_seen, now=now)


async def _apply_liveness_to_items(
    items: list[SessionListItem],
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None,
) -> None:
    """
    Attach runner + host liveness to session-list items when a lookup is
    wired.

    Both ``GET /v1/sessions`` and ``WS /v1/sessions/updates`` use this so
    HTTP reconciliation preserves the same ``runner_online`` /
    ``host_online`` fields that push frames patch into the web cache.

    :param items: Session-list rows to annotate.
    :param liveness_lookup: Bulk liveness lookup from session id to a
        :class:`SessionLiveness` pair, e.g.
        ``{"conv_abc123": SessionLiveness(runner_online=True,
        host_online=None)}``. ``None`` means this server cannot compute
        liveness for list rows, in which case both fields are left
        ``None``.
    :returns: ``None``. Mutates ``items`` in place.
    """
    if liveness_lookup is None or not items:
        return
    liveness = await asyncio.to_thread(liveness_lookup, [item.id for item in items])
    for item in items:
        result = liveness[item.id]
        item.runner_online = result.runner_online
        item.host_online = result.host_online
        # A dead runner's parked prompts died with it, but the persisted
        # pending count has no crash-time writer (a runner/host/replica that
        # dies without a graceful resolve never decrements the row) — so an
        # offline runner reads as zero pending rather than lighting a phantom
        # inbox badge over an empty prompt list. Reconciled durably when the
        # runner reconnects (see ``_on_runner_connect``'s pending resync).
        if not result.runner_online:
            item.pending_elicitations_count = 0
        item.background_work_running, item.blocked_on = _attention_for_runner(
            not result.runner_online, item.background_work_running, item.blocked_on
        )


def _attention_for_runner(
    runner_offline: bool, background_work_running: bool, blocked_on: str | None
) -> tuple[bool, str | None]:
    """
    Return a session's background-work flag and terminal block, given its runner.

    Background shells and terminal prompts end with their runner, which may die
    without reporting it; the runner re-reports both on reconnect.

    :param runner_offline: Whether the session's runner is known to be offline.
    :param background_work_running: The stored background-work flag.
    :param blocked_on: The stored terminal-block reason, e.g. ``"permission prompt"``.
    :returns: ``(False, None)`` for an offline runner, otherwise the stored values.
    """
    if runner_offline:
        return False, None
    return background_work_running, blocked_on


def _targeted_elicitation_event(
    event: dict[str, Any],
    *,
    target_session_id: str,
) -> dict[str, Any]:
    """
    Return an elicitation event annotated with its resolution target.

    Child-session elicitations can be mirrored into an ancestor's
    chat stream. The mirrored card is rendered in the ancestor
    conversation, but the harness Future still belongs to the child.
    ``target_session_id`` tells clients which session's resolve URL
    should receive the verdict.

    :param event: Original ``response.elicitation_request`` event,
        e.g. ``{"type": "response.elicitation_request",
        "elicitation_id": "elicit_abc", "params": {...}}``.
    :param target_session_id: Session that owns the parked
        elicitation, e.g. ``"conv_child123"``.
    :returns: A shallow event copy with a copied ``params`` dict
        carrying ``target_session_id``.
    """
    mirrored = dict(event)
    params = event.get("params")
    if isinstance(params, dict):
        mirrored["params"] = {**params, "target_session_id": target_session_id}
    else:
        mirrored["params"] = {"target_session_id": target_session_id}
    return mirrored


def _untargeted_elicitation_event(event: dict[str, Any]) -> dict[str, Any]:
    """
    Return ``event`` without an externally supplied ``params.target_session_id``.

    Runner streams are not trusted to name a resolve target; only
    :func:`_targeted_elicitation_event` sets one.

    :param event: ``response.elicitation_request`` event received from
        outside the server, e.g. from a runner stream.
    :returns: ``event`` itself when it names no target, else a shallow
        copy whose ``params`` omit the target.
    """
    params = event.get("params")
    if not isinstance(params, dict) or params.get("target_session_id") is None:
        return event
    untargeted = dict(event)
    untargeted["params"] = {k: v for k, v in params.items() if k != "target_session_id"}
    return untargeted


def _ancestor_session_ids(
    conv_store: ConversationStore,
    session_id: str,
    *,
    roots: dict[str, str] | None = None,
    conversations: dict[str, Conversation] | None = None,
) -> list[str]:
    """
    Return ancestor session ids for a session, nearest parent first.

    :param conv_store: Store used to read conversation parent links.
    :param session_id: Session to walk upward from, e.g.
        ``"conv_child123"``.
    :param roots: When given, receives the ``root_conversation_id`` of
        each session the walk reads, keyed by the id it was read under.
    :param conversations: Receives loaded rows for reuse by the publication's caller.
    :returns: Ancestor ids in parent-to-root order. Empty when the
        session is top-level or missing.
    """
    ancestors: list[str] = []
    seen = {session_id}
    current = conv_store.get_conversation(session_id)
    if conversations is not None and current is not None:
        conversations[current.id] = current
    if roots is not None and current is not None:
        roots[session_id] = current.root_conversation_id
    while current is not None and current.parent_conversation_id is not None:
        parent_id = current.parent_conversation_id
        if parent_id in seen:
            break
        ancestors.append(parent_id)
        seen.add(parent_id)
        current = conv_store.get_conversation(parent_id)
        if conversations is not None and current is not None:
            conversations[current.id] = current
        if roots is not None and current is not None:
            roots[parent_id] = current.root_conversation_id
    return ancestors


# Ancestor mirrors run on worker threads and can finish out of order; this
# keeps a late mirror from overwriting a newer state of the same card.
_ancestor_elicitation_mirror_lock = threading.Lock()


def _publish_elicitation_request_to_ancestors(
    conv_store: ConversationStore,
    session_id: str,
    event: dict[str, Any],
    *,
    conversations: dict[str, Conversation] | None = None,
) -> list[str]:
    """
    Mirror a child elicitation request into each ancestor stream.

    :param conv_store: Store used to discover ancestor sessions.
    :param session_id: Child session that owns the elicitation,
        e.g. ``"conv_child123"``.
    :param event: Event whose ``elicitation_id`` selects the child's current
        entry; mirrored as-is only when it has no id.
    :param conversations: Receives the rows loaded while finding ancestors.
    :returns: Ancestors that received the card, reused for assignment updates.
    """
    roots: dict[str, str] = {}
    ancestor_ids = _ancestor_session_ids(
        conv_store, session_id, roots=roots, conversations=conversations
    )
    # A recorded root lets snapshots of other trees skip a pending session unread.
    if session_id in roots:
        pending_elicitations.record_root(session_id, roots[session_id])
    if not ancestor_ids:
        return []
    elicitation_id = event.get("elicitation_id")
    with _ancestor_elicitation_mirror_lock:
        if isinstance(elicitation_id, str) and elicitation_id:
            # Mirror the child's current entry: a newer delivery state or a
            # resolution may have landed while this mirror waited for a thread.
            current = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
            if current is None:
                return []
            event = current[1]
        mirrored = _targeted_elicitation_event(event, target_session_id=session_id)
        for ancestor_id in ancestor_ids:
            session_stream.publish(ancestor_id, mirrored)
            if ancestor_id in roots:
                pending_elicitations.record_root(ancestor_id, roots[ancestor_id])
    return ancestor_ids


def _publish_elicitation_resolved_to_ancestors(
    conv_store: ConversationStore,
    session_id: str,
    elicitation_id: str,
    action: str | None = None,
    reason: str | None = None,
    *,
    ancestor_ids: tuple[str, ...] | None = None,
) -> None:
    """
    Mirror an elicitation-resolved event into each ancestor stream.

    :param conv_store: Store used to discover ancestor sessions.
    :param session_id: Child session that owns the elicitation,
        e.g. ``"conv_child123"``.
    :param elicitation_id: Elicitation correlation id, e.g.
        ``"elicit_abc123"``.
    :param action: Optional MCP verdict carried through to the
        mirrors; see :func:`_publish_elicitation_resolved`.
    :param reason: Optional no-verdict reason carried through to the
        mirrors; see :func:`_publish_elicitation_resolved`.
    """
    ancestors = (
        _ancestor_session_ids(conv_store, session_id) if ancestor_ids is None else ancestor_ids
    )
    with _ancestor_elicitation_mirror_lock:
        if pending_elicitations.lookup(elicitation_id, conversation_id=session_id) is not None:
            return  # The child re-asked under this id; its request mirror owns the card.
        for ancestor_id in ancestors:
            _publish_elicitation_resolved(
                ancestor_id, elicitation_id, action=action, reason=reason
            )


def _pending_elicitation_snapshot_for_session(
    conv_store: ConversationStore,
    conv: Conversation,
) -> list[dict[str, Any]]:
    """
    Return pending elicitation events visible from a session snapshot.

    The current session's own outstanding prompts are returned first.
    Pending prompts from descendant sub-agents are appended with
    ``params.target_session_id`` so a cold-loaded ancestor chat can
    render and resolve child approvals.
    Duplicate ids are skipped because live mirroring also records the
    ancestor copy in the in-memory index.

    Descendants are found by walking up from the sessions that have a
    prompt, so the database work follows their depth rather than the
    size of the snapshotted session's tree. Pending sessions recorded
    under another root are skipped without a read.

    :param conv_store: Store used to read the pending sessions' ancestors.
    :param conv: Session conversation being snapshotted.
    :returns: Pending elicitation event dicts suitable for
        :class:`SessionResponse.pending_elicitations`.
    """
    events = pending_elicitations.snapshot_for(conv.id)
    other_pending = [
        session_id
        for session_id in pending_elicitations.pending_session_ids()
        if session_id != conv.id
    ]
    # A session's root never changes, so one recorded under another root would
    # fail the walk's root check below; skip it before the walk reads it.
    roots = pending_elicitations.roots_for(other_pending)
    other_pending = [
        session_id
        for session_id in other_pending
        if session_id not in roots or roots[session_id] == conv.root_conversation_id
    ]
    if not other_pending:
        return events
    seen = {
        event.get("elicitation_id")
        for event in events
        if isinstance(event.get("elicitation_id"), str)
    }
    for child_id in _pending_descendant_session_ids(conv_store, conv, other_pending):
        for event in pending_elicitations.snapshot_for(child_id):
            elicitation_id = event.get("elicitation_id")
            if isinstance(elicitation_id, str) and elicitation_id in seen:
                continue
            if isinstance(elicitation_id, str):
                seen.add(elicitation_id)
            events.append(_targeted_elicitation_event(event, target_session_id=child_id))
    return events


def _pending_descendant_session_ids(
    conv_store: ConversationStore,
    conv: Conversation,
    candidate_ids: list[str],
) -> list[str]:
    """
    Return the candidates that are visible sub-agent descendants of ``conv``.

    Matches what listing ``conv``'s sub-agent tree would reach: every
    session on the path below ``conv`` must be a readable, unarchived
    ``sub_agent``. All candidates move up one level per batch read, so
    database cost follows the deepest candidate's depth, not the tree size.
    Shared ancestor paths are resolved once per call. A session's root never
    changes, so candidates from another tree stop after the first read.

    :param conv_store: Store used to batch-read conversations.
    :param conv: Session whose descendants are wanted.
    :param candidate_ids: Sessions to test, e.g. those with a pending
        prompt. Returned in this order.
    :returns: The ``candidate_ids`` below ``conv``.
    """

    def on_visible_path(node: Conversation) -> bool:
        return (
            node.kind == "sub_agent"
            and not node.archived
            and node.root_conversation_id == conv.root_conversation_id
        )

    known: dict[str, Conversation | None] = {}
    frontier = list(dict.fromkeys(candidate_ids))
    while frontier:
        fetched = conv_store.get_conversations(frontier)
        known.update({session_id: fetched.get(session_id) for session_id in frontier})
        next_ids: list[str] = []
        for session_id in frontier:
            node = known[session_id]
            if node is None or not on_visible_path(node):
                continue
            parent_id = node.parent_conversation_id
            if parent_id is not None and parent_id != conv.id and parent_id not in known:
                next_ids.append(parent_id)
        frontier = list(dict.fromkeys(next_ids))

    descendant_by_id: dict[str, bool] = {}

    def below_conv(session_id: str) -> bool:
        visited: set[str] = set()
        current: str | None = session_id
        is_descendant = False
        while current is not None and current not in visited:
            if current in descendant_by_id:
                is_descendant = descendant_by_id[current]
                break
            visited.add(current)
            node = known.get(current)
            if node is None or not on_visible_path(node):
                break
            if node.parent_conversation_id == conv.id:
                is_descendant = True
                break
            current = node.parent_conversation_id
        for visited_id in visited:
            descendant_by_id[visited_id] = is_descendant
        return is_descendant

    return [session_id for session_id in dict.fromkeys(candidate_ids) if below_conv(session_id)]


def _publish_input_consumed(
    session_id: str,
    item: ConversationItem,
    cleared_pending_id: str | None = None,
) -> None:
    """
    Publish a ``session.input.consumed`` event for a just-persisted
    conversation item.

    Mirrors the wire shape consumers depend on for rendering the
    input (user message bubble, tool-result block, etc.) at the
    moment of acceptance.

    :param session_id: The session/conversation identifier whose
        stream should receive the event.
    :param item: The persisted :class:`ConversationItem` carrying
        the canonical ``id`` / ``type`` / ``data`` fields.
    :param cleared_pending_id: When this message drained a
        :mod:`omnigent.runtime.pending_inputs` entry (native-terminal
        web message mirrored back from the transcript), that entry's
        id, e.g. ``"pending_a1b2c3"`` — so clients drop the optimistic
        bubble by id. ``None`` when nothing was drained.

    Hidden context items (``is_meta``, e.g. injected skill text or a
    Claude background-task notification) are published too, flagged in
    ``data.is_meta``: subscribers hide or re-label them, and the web UI
    shows the task notification as a system marker so the turn Claude
    resumes on it starts a new bubble.
    """
    event = SessionInputConsumedEvent(
        type="session.input.consumed",
        data=SessionInputConsumedPayload(
            item_id=item.id,
            type=item.type,
            data=item.data.model_dump() if item.data is not None else {},
            created_by=item.created_by,
            cleared_pending_id=cleared_pending_id,
        ),
    )
    session_stream.publish(session_id, event.model_dump())


# Wall-clock start of each session's in-flight compaction. A long compaction
# re-announces in_progress on every status poll; carrying one stable
# started_at lets clients anchor their elapsed counter to the true start,
# even across a page reload (the live stream has no replay).
_compaction_started_at: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


def _publish_compaction_in_progress(session_id: str) -> None:
    """
    Publish the standard compaction progress event to a session stream.

    Repeated calls while the same compaction runs reuse the ``started_at``
    recorded on the first call; ``completed``/``failed`` clear it so the
    next compaction starts a fresh clock.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """
    started_at = _compaction_started_at.setdefault(session_id, int(time.time()))
    session_stream.publish(
        session_id,
        {"type": "response.compaction.in_progress", "started_at": started_at},
    )


def _publish_compaction_completed(session_id: str, total_tokens: int | None) -> None:
    """
    Publish the compaction-finished event to a session stream.

    Emitted after :func:`compact_conversation_now` returns
    successfully. Clients that rendered a spinner on the
    ``response.compaction.in_progress`` event should upgrade it to
    the permanent "Conversation compacted" marker on this event.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param total_tokens: Tiktoken estimate of the post-compaction
        context size, e.g. ``8421``. ``None`` when unavailable.
    """
    _compaction_started_at.pop(session_id, None)
    payload: dict[str, object] = {"type": "response.compaction.completed"}
    if total_tokens is not None:
        payload["total_tokens"] = total_tokens
    session_stream.publish(session_id, payload)


def _publish_compaction_failed(session_id: str) -> None:
    """
    Publish the compaction-failed event to a session stream.

    Emitted when :func:`compact_conversation_now` raises. Clients
    that rendered a spinner on the
    ``response.compaction.in_progress`` event should dismiss it
    without leaving a permanent marker — the conversation history
    was not modified.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """
    _compaction_started_at.pop(session_id, None)
    session_stream.publish(session_id, {"type": "response.compaction.failed"})


def _publish_external_assistant_message(
    session_id: str,
    item: ConversationItem,
    *,
    response_id: str,
    agent_name: str,
) -> None:
    """
    Broadcast an assistant message appended outside the task runtime.

    Terminal-backed integrations such as native Claude produce output
    in a live terminal first, then mirror the semantic text into AP.
    There is no ``agent_task`` to watch, so this helper publishes the
    completed output item directly. The browser reducer renders the
    persisted message content from ``response.output_item.done``;
    emitting synthetic text deltas here would duplicate the same
    transcript item when the snapshot path also sees it.

    :param session_id: Session/conversation identifier.
    :param item: Persisted assistant message item.
    :param response_id: Legacy endpoint response id. The persisted
        item already carries this value, so the publisher does not
        need it separately.
    :param agent_name: Legacy endpoint agent/model name. The
        persisted item already carries this value.
    :returns: None.
    """
    del response_id, agent_name
    api_item = item.to_api_dict()
    event = OutputItemDoneEvent(type="response.output_item.done", item=api_item)
    session_stream.publish(session_id, event.model_dump())


def _resolve_llm_model(
    conv: Conversation | None,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> str | None:
    """
    Resolve the LLM model identifier from a conversation's agent spec.

    Uses injected agent dependencies when available, falling back to the
    runtime globals for legacy callers. Returns ``None`` when the conversation
    has no agent binding or the spec cannot be loaded.

    :param conv: The conversation entity, or ``None``.
    :param agent_store: Optional store for resolving the bound agent.
    :param agent_cache: Optional cache for loading the bound agent spec.
    :returns: Model string (e.g. ``"databricks-gpt-5-5"``), or
        ``None`` when unavailable.
    """
    if conv is None or conv.agent_id is None:
        return None
    try:
        # Import ``get_agent_cache`` from the runtime at call time so a test
        # patching ``omnigent.runtime.get_agent_cache`` is honored (the
        # module-level name is a facade proxy that bypasses that patch).
        from omnigent.runtime import get_agent_cache

        if agent_store is None:
            from omnigent.runtime._globals import _agent_store

            agent_store = _agent_store
        if agent_store is None:
            return None
        if agent_cache is None:
            agent_cache = get_agent_cache()
        agent = agent_store.get(conv.agent_id)
        if agent is None:
            return None
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        return loaded.spec.llm.model if loaded.spec.llm else None
    # UUID bind failures are wrapped by SQLAlchemy; do not hide broader DB errors.
    except (
        KeyError,
        AttributeError,
        ValueError,
        ImportError,
        OSError,
        RuntimeError,
        StatementError,
        # A corrupt/unparseable cached bundle (e.g. a spec-load race) must
        # degrade the same as a missing agent, not crash the caller.
        OmnigentError,
    ):
        # ``RuntimeError`` covers ``get_agent_cache()`` before the runtime is
        # initialized: this is a best-effort display resolver (now also called
        # on native cost-only broadcasts), so an uninitialized runtime must
        # degrade to "model unknown" — the cost still records, just unattributed.
        return None


def _resolve_harness(*args: Any, **kwargs: Any) -> str | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._resolve_harness(*args, **kwargs)


def _resolve_harness_impl(
    conv: Conversation | None,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    agents_by_id: Mapping[str, Agent] | None = None,
    agent: Agent | None = None,
) -> str | None:
    """
    Resolve the canonical harness for a conversation's bound agent.

    Mirrors :func:`_resolve_llm_model`: loads the parsed spec via the agent
    cache and returns the executor's harness
    (``executor.config["harness"]``, else ``executor.type``), canonicalized.
    Surfacing this on :class:`SessionResponse` lets the REPL render the
    active credential for the correct provider *family* — anthropic for
    claude-sdk, openai for codex / openai-agents — instead of guessing the
    family from the model string (which is wrong when the agent declares no
    model, e.g. a generic-provider launcher).

    :param conv: The conversation entity, or ``None``.
    :param agent_store: Optional store for resolving the bound agent.
    :param agent_cache: Optional cache for loading the bound agent spec.
    :param agents_by_id: Optional preloaded agents, avoiding per-session store reads.
    :param agent: The bound agent row when the caller already holds it, so
        the store is not read again. Ignored unless it is ``conv``'s agent.
    :returns: The canonical harness (e.g. ``"openai-agents"`` or
        ``"claude-sdk"``), or ``None`` when unavailable.
    """
    if conv is None:
        return None
    # A persisted per-session override (validated + canonicalized at
    # create) wins over the spec's declared harness, so the snapshot
    # reports what the runner actually spawns.
    if conv.harness_override:
        return conv.harness_override
    if conv.agent_id is None:
        return None
    try:
        from omnigent.harness_aliases import canonicalize_harness
        from omnigent.runtime import get_agent_cache

        if agents_by_id is not None:
            agent = agents_by_id.get(conv.agent_id)
        elif agent is None or agent.id != conv.agent_id:
            if agent_store is None:
                from omnigent.runtime._globals import _agent_store

                agent_store = _agent_store
            if agent_store is None:
                return None
            agent = agent_store.get(conv.agent_id)
        if agent is None:
            return None
        if agent_cache is None:
            agent_cache = get_agent_cache()
        spec = agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        executor = spec.executor
        # For a bundled-agent head sub-agent, report the HEAD's own harness,
        # not the bundle brain's — `harness` is this session's provider family
        # (a gpt head runs codex, not the claude-sdk brain). Falls back to the
        # brain harness when the head declares none or can't be matched.
        if conv.sub_agent_name:
            from omnigent.runtime.workflow import _find_spec_by_name

            sub = _find_spec_by_name(spec, conv.sub_agent_name)
            if sub is not None:
                executor = sub.executor
        harness = (
            executor.config.get("harness") or spec.executor.config.get("harness") or executor.type
        )
        return canonicalize_harness(harness) or harness
    # UUID bind failures are wrapped by SQLAlchemy; do not hide broader DB errors.
    except (
        KeyError,
        AttributeError,
        ValueError,
        ImportError,
        OSError,
        RuntimeError,
        StatementError,
        # A corrupt/unparseable cached bundle (e.g. a spec-load race) must
        # degrade the same as a missing agent, not crash the caller.
        OmnigentError,
    ):
        return None


def _activity_http_status(exc: BaseException) -> int:
    """HTTP status for a failed operation: ``OmnigentError.http_status``, else an
    ``HTTPException``'s ``status_code``, else 500."""
    http_status = getattr(exc, "http_status", None)
    if isinstance(http_status, int):
        return http_status
    status_code = getattr(exc, "status_code", None)
    return status_code if isinstance(status_code, int) else 500


def _read_session_for_activity(
    conversation_store: ConversationStore, session_id: str
) -> tuple[Conversation | None, str | None]:
    """Read *session_id*'s row and its harness for a CreateSession activity record.

    Both read the stores, so call this off the event loop. The row is read
    without its labels, which the record does not use. A harness that cannot be
    resolved is ``None`` rather than an error.
    """
    conv = conversation_store.get_conversation(session_id, label_keys=())
    try:
        harness = _resolve_harness(conv)
    except Exception:  # noqa: BLE001 - activity logging must never break the request
        _logger.debug("activity: session harness lookup failed", exc_info=True)
        harness = None
    return conv, harness


def _emit_create_session(
    *,
    session_id: str,
    conv: Conversation | None,
    is_fork: bool,
    agent_source: str | None,
    http_status: int,
    harness: str | None = None,
    host_type: str | None = None,
    has_git_workspace: bool = False,
    num_initial_items: int = 0,
    cost_control_mode_override: str | None = None,
    has_host: bool = False,
) -> None:
    """Request activity record for a session create, from the json, multipart and
    fork create paths. Never raises.

    Conversation-derived attributes come from ``conv``; request-derived ones, and
    ``harness`` (which reads the stores), are passed by the caller. On the failure
    path ``conv`` is ``None`` and ``session_id`` is empty.
    """
    if not request_activity_enabled(SESSION_CREATED):
        return
    emit_request_activity(
        SESSION_CREATED,
        {
            "session.id": session_id or None,
            "http.response.status_code": http_status,
            "omnigent.agent.id": conv.agent_id if conv is not None else None,
            "omnigent.session.is_fork": is_fork,
            # "existing" | "bundled"
            "omnigent.session.agent_source": agent_source,
            # Canonical harness id, e.g. "claude-native".
            "omnigent.session.harness": harness,
            # Absent when the session's row is unknown, as on the failure path.
            "omnigent.session.is_sub_agent": conv.kind == "sub_agent"
            if conv is not None
            else None,
            "omnigent.session.parent_id": conv.parent_conversation_id
            if conv is not None
            else None,
            "omnigent.session.root_id": conv.root_conversation_id if conv is not None else None,
            # "external" | "managed"
            "omnigent.host.type": host_type,
            "omnigent.session.has_host": has_host,
            "omnigent.session.has_git_workspace": has_git_workspace,
            "omnigent.session.initial_item_count": num_initial_items,
            # "on" | "off"; absent when the agent's default applies.
            "omnigent.session.cost_control_mode_override": cost_control_mode_override,
        },
    )


def _emit_continued_session(
    *,
    session_id: str,
    conv: Conversation | None,
    harness: str | None = None,
    host_registry: Any,
    http_status: int,
) -> None:
    """Session-create record for the fork a ``/rewind``, ``/clear`` or role restart
    continues its source in, which skips the fork route's emit.

    The fork keeps its source's placement, so ``host_type`` reflects that host:
    "managed" while a server-provisioned host holds it, otherwise "external".
    ``conv`` is ``None`` when the fork could not be read. Never raises.
    """
    if not request_activity_enabled(SESSION_CREATED):
        return
    from omnigent.server.sharing_settings import host_is_managed_sandbox

    host_id = conv.host_id if conv is not None else None
    try:
        managed = host_is_managed_sandbox(host_registry, host_id)
    except Exception:  # noqa: BLE001 - activity logging must never break the request
        _logger.debug("activity: continued session host lookup failed", exc_info=True)
        managed = False
    _emit_create_session(
        session_id=session_id,
        conv=conv,
        is_fork=True,
        agent_source=None,
        harness=harness,
        host_type="managed" if managed else "external",
        has_host=host_id is not None,
        http_status=http_status,
    )


def _emit_set_session_model(
    *,
    session_id: str,
    prev_conv: Conversation | None,
    change: str,
    model: str | None,
    silent: bool,
    http_status: int,
) -> None:
    """Request activity record for a model change on the session PATCH.

    The caller emits only for an explicit, non-silent model change, so
    ``silent`` (the request's flag) is false on every record today. ``prev_conv``
    is the pre-update row: its ``model_override`` is the model switched away
    from, and its cost-control override the one in force before this PATCH,
    which a PATCH can change, so not the one the session was created with.
    Never raises.
    """
    if not request_activity_enabled(SESSION_MODEL_SET):
        return
    emit_request_activity(
        SESSION_MODEL_SET,
        {
            "session.id": session_id,
            "http.response.status_code": http_status,
            "omnigent.session.root_id": (
                prev_conv.root_conversation_id if prev_conv is not None else None
            ),
            "omnigent.session.is_sub_agent": (
                prev_conv is not None and prev_conv.kind == "sub_agent"
            ),
            # "set" | "cleared"
            "omnigent.model.change": change,
            # The new model override; absent on a clear.
            "omnigent.model.id": model,
            # The override in force before this change; absent when there was none.
            "omnigent.model.previous_id": (
                prev_conv.model_override if prev_conv is not None else None
            ),
            # "on" | "off", in force before this PATCH; absent when the agent's
            # default applied.
            "omnigent.session.previous_cost_control_mode_override": (
                prev_conv.cost_control_mode_override if prev_conv is not None else None
            ),
            "omnigent.model.silent": silent,
        },
    )


def _reported_token_count(value: object) -> int | None:
    """``int(value)`` for a reported number, else ``None``, so an unreported
    bucket stays unknown rather than 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _turn_completion_attributes(
    session_id: str,
    evt_type: str,
    event: object,
    conv: Conversation | None,
    *,
    duration_ms: int | None,
    time_to_first_token_ms: int | None,
    tool_call_count: int | None,
    response_id: str | None = None,
    acceptance_only: bool = False,
) -> dict[str, AttributeValue | None]:
    """Attributes of a turn-completed record, from the terminal event and the
    session row (``None`` when it could not be read). ``acceptance_only`` marks a
    native harness's terminal, which reports the prompt accepted, not the turn's end."""
    response = event.get("response") if isinstance(event, dict) else None
    response = response if isinstance(response, dict) else {}
    error = response.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    attributes: dict[str, AttributeValue | None] = {
        "session.id": session_id,
        # "completed" | "failed" | "incomplete" | "cancelled"
        "omnigent.turn.final_status": evt_type.removeprefix("response."),
        # Both absent when the session's row could not be read. Every session has a
        # root (a top-level session is its own), so a missing root id marks that read.
        "omnigent.session.root_id": conv.root_conversation_id if conv is not None else None,
        "omnigent.session.is_sub_agent": conv.kind == "sub_agent" if conv is not None else None,
        # The terminal response's id, so a consumer that also sees the turn end
        # elsewhere can count the turn once.
        "gen_ai.response.id": response_id or None,
        "error.type": error_code if isinstance(error_code, str) else None,
        # Absent when the turn did not arm the relay's timers (no response.in_progress).
        "omnigent.turn.duration_ms": duration_ms,
        "omnigent.turn.time_to_first_token_ms": time_to_first_token_ms,
        "omnigent.turn.tool_call_count": tool_call_count,
        # A native harness's terminal comes when its terminal accepts the prompt, so
        # the timing above runs to acceptance and its text and tools aren't counted.
        "omnigent.turn.acceptance_only": True if acceptance_only else None,
    }
    usage = response.get("usage")
    if isinstance(usage, dict):
        # The turn's own usage, as a responses-API executor reports it.
        model = usage.get("model")
        attributes.update(
            {
                "gen_ai.response.model": model if isinstance(model, str) and model else None,
                "gen_ai.usage.input_tokens": _reported_token_count(usage.get("input_tokens")),
                "gen_ai.usage.output_tokens": _reported_token_count(usage.get("output_tokens")),
                "gen_ai.usage.cache_read.input_tokens": _reported_token_count(
                    usage.get("cache_read_input_tokens")
                ),
                "gen_ai.usage.cache_creation.input_tokens": _reported_token_count(
                    usage.get("cache_creation_input_tokens")
                ),
            }
        )
    else:
        # No per-turn usage, as from a native harness: the session's cumulative
        # usage so far, from which a consumer can take each turn's delta.
        session_usage = conv.session_usage if conv is not None else None
        session_usage = session_usage if isinstance(session_usage, dict) else {}
        by_model = session_usage.get("by_model")
        attributes.update(
            {
                "omnigent.session.usage.model": (
                    next(iter(by_model))
                    if isinstance(by_model, dict) and len(by_model) == 1
                    else None
                ),
                "omnigent.session.usage.input_tokens": _reported_token_count(
                    session_usage.get("input_tokens")
                ),
                "omnigent.session.usage.output_tokens": _reported_token_count(
                    session_usage.get("output_tokens")
                ),
                "omnigent.session.usage.cache_read_input_tokens": _reported_token_count(
                    session_usage.get("cache_read_input_tokens")
                ),
            }
        )
    return attributes


async def _emit_turn_completion(
    session_id: str,
    evt_type: str,
    event: object,
    conversation_store: ConversationStore,
    *,
    duration_ms: int | None = None,
    time_to_first_token_ms: int | None = None,
    tool_call_count: int | None = None,
    response_id: str | None = None,
    conversation: Conversation | None = None,
    pane_harness: Callable[[Conversation], str | None] | None = None,
) -> None:
    """Request activity record for a turn that reached a terminal state. Never raises.

    Does nothing, and reads nothing, when the record is off. Timing comes from the
    relay's response-stream timers; ``None`` means the turn did not arm them, so
    the value is unknown rather than 0. ``response_id`` is the terminal
    response's id. ``conversation`` is the session's row when the caller already
    read it; otherwise it is read here, off the event loop, with only the
    wrapper label when ``pane_harness`` needs it and no labels otherwise.
    ``pane_harness`` resolves the harness a session's pane runs; when it names a
    native harness, a ``response.completed`` record is marked acceptance-only.
    A failed session read still emits the record, without the session's attributes.
    """
    if not request_activity_enabled(TURN_COMPLETED):
        return
    conv = conversation
    try:
        if conv is None:
            conv = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
                label_keys=(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY,) if pane_harness else (),
            )
    except Exception as exc:  # noqa: BLE001 - activity logging must never break the relay
        _logger.warning("activity: turn completion session read failed: %s", type(exc).__name__)
        conv = None
    acceptance_only = False
    if conv is not None and pane_harness is not None and evt_type == "response.completed":
        from omnigent.harness_aliases import is_native_harness

        try:
            acceptance_only = is_native_harness(await asyncio.to_thread(pane_harness, conv))
        except Exception as exc:  # noqa: BLE001 - activity logging must never break the relay
            _logger.warning(
                "activity: turn completion harness lookup failed: %s", type(exc).__name__
            )
    try:
        attributes = _turn_completion_attributes(
            session_id,
            evt_type,
            event,
            conv,
            duration_ms=duration_ms,
            time_to_first_token_ms=time_to_first_token_ms,
            tool_call_count=tool_call_count,
            response_id=response_id,
            acceptance_only=acceptance_only,
        )
    except Exception:  # noqa: BLE001 - activity logging must never break the relay
        _logger.warning("activity: turn completion record failed", exc_info=True)
        return
    emit_request_activity(TURN_COMPLETED, attributes)


def _validated_harness_override(value: str | None, agent: Agent) -> str | None:
    """
    Validate + canonicalize a session-create ``harness_override``.

    Mirrors the CLI's ``--harness`` rules (``_apply_harness_override_to_executor``
    in ``omnigent/chat.py``): the canonical name must be a known bundle
    harness, and the bound agent must be an ``executor.type: omnigent``
    spec — other executor types have no ``config.harness``, so an
    override there would be a silent no-op.

    :param value: The raw override from the request body, e.g. ``"pi"``
        or the ``"openai-agents-sdk"`` alias. ``None`` means no override.
    :param agent: The bound agent row (already fetched by the caller).
    :returns: The canonical id, preserving a namespaced ACP selection.
    :raises OmnigentError: ``invalid_input`` for an unknown harness, a
        non-omnigent executor type, or an unloadable agent bundle.
    """
    if value is None:
        return None
    from omnigent.runtime import get_agent_cache

    canonical = canonical_harness_override(value)
    try:
        loaded = get_agent_cache().load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError) as exc:
        raise OmnigentError(
            f"harness_override requires a loadable agent spec; "
            f"agent {agent.name!r} failed to load: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    require_harness_override_executor(agent, loaded.spec)
    return canonical


def _validated_harness_override_executor_type(agent: Agent) -> None:
    """Validate that *agent* is an ``executor.type: omnigent`` spec.

    Used by the ``"auto"`` harness path to enforce the same executor-type
    gate as :func:`_validated_harness_override` without requiring a concrete
    harness name (the real harness is resolved at first-message time).

    :raises OmnigentError: ``invalid_input`` when the agent is not an
        omnigent executor type or the bundle cannot be loaded.
    """
    from omnigent.runtime import get_agent_cache

    try:
        loaded = get_agent_cache().load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError) as exc:
        raise OmnigentError(
            f"harness_override 'auto' requires a loadable agent spec; "
            f"agent {agent.name!r} failed to load: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    require_harness_override_executor(agent, loaded.spec, auto=True)


def _utc_day(epoch_seconds: int) -> str:
    """
    Convert a Unix epoch timestamp to its UTC calendar day.

    :param epoch_seconds: Unix epoch seconds, e.g. ``1749081600``.
    :returns: The UTC date as ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
    """
    from datetime import datetime

    return datetime.fromtimestamp(epoch_seconds, tz=UTC).date().isoformat()


def _record_daily_cost(
    conv: Conversation | None,
    delta_usd: float,
    conversation_store: ConversationStore,
) -> None:
    """
    Add a turn's LLM cost to the session owner's daily rollup.

    Record every priced turn, including sessions without a budget policy.
    Bucket spending by the current UTC day; nonpositive deltas and sessions
    without a resolvable owner are no-ops.

    Read the owner's username and generation together, falling back to the
    root session for a sub-agent without its own grant. Retain that snapshot
    through the locked write so deletion or re-registration cannot transfer
    old work's spending to a new account.

    :param conv: The conversation row for the session, or ``None``
        (a no-op — no owner to attribute to).
    :param delta_usd: The turn's cost in USD; ``<= 0`` is a no-op.
    :param conversation_store: Store for the owner lookup and the
        daily-cost UPSERT.
    """
    if conv is None or delta_usd <= 0:
        return
    owner = _daily_cost_owner(conv, conversation_store)
    from omnigent.server.session_hooks import notify_cost_delta

    # Also for sessions without an owner grant, such as a single-user server's.
    notify_cost_delta(conv, owner.user_id if owner is not None else None, delta_usd)
    if owner is None:
        return
    from omnigent.db.account_authority import target_account_scope
    from omnigent.db.utils import now_epoch

    with target_account_scope(owner.user_id, owner.generation):
        conversation_store.add_daily_cost(owner.user_id, _utc_day(now_epoch()), delta_usd)


def _daily_cost_owner(conv: Conversation, conversation_store: ConversationStore) -> Any:
    """Return the account a session's spend is attributed to, or ``None``.

    The session owner, falling back to the root session's owner for a
    sub-agent without its own grant, so sub-agent spend is attributed
    rather than silently dropped.
    """
    owner = conversation_store.get_session_owner_authority(conv.id)
    if owner is None and conv.root_conversation_id != conv.id:
        owner = conversation_store.get_session_owner_authority(conv.root_conversation_id)
    return owner


def _set_usage_and_record_daily_cost(
    session_id: str,
    conv: Conversation | None,
    usage: dict[str, Any],
    delta_usd: float,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist a session's usage and add its cost growth to the owner's daily rollup.

    Same writes as ``set_session_usage`` followed by :func:`_record_daily_cost`,
    but in one transaction: each write transaction costs a commit, and on a
    durable MySQL or PostgreSQL that commit is the largest part of a usage
    report. The owner is looked up first, outside the transaction, and the
    cost hooks are notified only once the write has committed.

    :param session_id: The session whose usage is written, e.g. ``"conv_abc"``.
    :param conv: The session's freshly read row (owner lookup), or ``None``
        (no daily cost: no owner to attribute to).
    :param usage: The complete usage dict to persist.
    :param delta_usd: The report's cost growth in USD; ``<= 0`` records no
        daily cost (the usage is still written).
    :param conversation_store: Store for the owner lookup and the write.
    """
    priced = conv is not None and delta_usd > 0
    owner = _daily_cost_owner(conv, conversation_store) if priced else None
    if owner is None:
        conversation_store.set_session_usage(session_id, usage)
    else:
        from omnigent.db.account_authority import target_account_scope
        from omnigent.db.utils import now_epoch
        from omnigent.stores.conversation_store import DailyCostDelta

        with target_account_scope(owner.user_id, owner.generation):
            conversation_store.set_session_usage(
                session_id,
                usage,
                daily_cost=DailyCostDelta(owner.user_id, _utc_day(now_epoch()), delta_usd),
            )
    if priced:
        from omnigent.server.session_hooks import notify_cost_delta

        # Only after the write: a report that rolled back is sent again from the same baseline,
        # so notifying it too would count its growth twice. Also for sessions without an owner
        # grant, such as a single-user server's.
        notify_cost_delta(conv, owner.user_id if owner is not None else None, delta_usd)


HIDE_COST_ENV_VAR = "OMNIGENT_HIDE_COST"


def cost_display_hidden() -> bool:
    """Whether the operator hides USD cost from session views."""
    return env_var_is_truthy(HIDE_COST_ENV_VAR)


def _priced_cost_for_display(usage: dict[str, Any]) -> float | None:
    """
    Extract ``total_cost_usd`` for client display, or ``None`` when unpriced.

    The key is present only when a turn was priced, so its absence ("—" in
    the UI) is distinct from a priced ``$0.00``. The cost-budget policy is
    unaffected — it reads the value with a ``0.0`` default.

    Operators whose catalog and harness costs are both non-authoritative set
    ``OMNIGENT_HIDE_COST=1`` to report sessions as unpriced in the session view
    (snapshot, ``session.usage`` events, per-model breakdown). Token counts, the
    stored cost budget policies read, and the ``/v1/usage`` report are kept.

    :param usage: A conversation's ``session_usage`` dict, e.g.
        ``{"input_tokens": 1200, "total_cost_usd": 0.42}`` (priced) or
        ``{"input_tokens": 1200}`` (unpriced — no cost key).
    :returns: The cumulative cost in USD when priced, else ``None``.
    """
    if "total_cost_usd" not in usage or cost_display_hidden():
        return None
    try:
        return float(usage["total_cost_usd"])
    except (TypeError, ValueError):
        # Defensive: a malformed persisted value must not break the
        # snapshot / SSE emit. Treat it as unpriced.
        return None


def _model_usage_bucket(usage: dict[str, Any], model: str) -> dict[str, float]:
    """
    Get-or-create the per-model usage sub-bucket inside ``usage["by_model"]``.

    The nested ``by_model`` map attributes token/cost usage to the specific
    LLM that produced it, keyed on the raw harness-reported model id (faithful
    and simplest — alias normalization is intentionally deferred). This mutates
    ``usage`` in place, creating ``by_model`` and the per-model dict on first
    use, and returns the model's bucket for the caller to increment / set.

    :param usage: The conversation's mutable ``session_usage`` dict.
    :param model: The raw harness model id, e.g. ``"claude-sonnet-4-6"`` or
        ``"databricks-gpt-5-5"``.
    :returns: The mutable per-model bucket, e.g. ``{"input_tokens": 1200}``.
    """
    raw_by_model = usage.setdefault("by_model", {})
    if not isinstance(raw_by_model, dict):
        raw_by_model = {}
        usage["by_model"] = raw_by_model
    by_model = cast(dict[str, Any], raw_by_model)
    raw_bucket = by_model.setdefault(model, {})
    if not isinstance(raw_bucket, dict):
        raw_bucket = {}
        by_model[model] = raw_bucket
    return cast(dict[str, float], raw_bucket)


def _add_model_usage_delta(
    bucket: dict[str, float],
    token_deltas: dict[str, int],
    cost_delta: float | None,
) -> None:
    """
    Add one turn's per-model token/cost deltas into a model bucket (ADD).

    Mirrors the flat-counter increments in :func:`_accumulate_session_usage`
    so the per-model totals stay consistent with the flat totals: every flat
    increment is matched by an increment to exactly one model bucket, so the
    sum of per-model buckets equals the flat total. ``cost_delta`` is added
    only when the turn was priced (``None`` otherwise), preserving the
    "priced ⟺ ``total_cost_usd`` key present" contract at the per-model level.

    :param bucket: The model's mutable bucket from :func:`_model_usage_bucket`.
    :param token_deltas: This turn's per-bucket token counts to add, keyed by
        the same names as :data:`_TOKEN_BREAKDOWN_KEYS`, e.g.
        ``{"input_tokens": 1200, "output_tokens": 340, ...}``.
    :param cost_delta: This turn's priced cost in USD to add, or ``None`` when
        the turn was unpriced (the model's cost key stays absent).
    """
    for key, delta in token_deltas.items():
        bucket[key] = bucket.get(key, 0) + delta
    if cost_delta is not None:
        bucket["total_cost_usd"] = bucket.get("total_cost_usd", 0.0) + cost_delta


def _usage_by_model_for_display(usage: dict[str, Any]) -> dict[str, ModelUsage] | None:
    """
    Project the nested ``by_model`` usage map into typed :class:`ModelUsage`.

    Companion to :func:`_token_breakdown_for_display` for the per-model view:
    reads ``usage["by_model"]`` (the subtree-summed map from
    :func:`load_session_usage`) and builds a ``{model_id: ModelUsage}`` dict
    for the API. Token buckets are coerced to ``int`` and ``total_cost_usd``
    to ``float``; an absent bucket stays ``None`` on the model (so a model
    that was never priced has no cost), and malformed values are skipped.

    :param usage: A subtree-summed usage dict, e.g.
        ``{"input_tokens": 1500, "by_model": {"claude-sonnet-4-6":
        {"input_tokens": 1500, "total_cost_usd": 0.42}}}``.
    :returns: The per-model map, or ``None`` when no per-model usage is
        present (so ``exclude_none`` omits the field entirely).
    """
    by_model = usage.get("by_model")
    if not isinstance(by_model, dict) or not by_model:
        return None
    result: dict[str, ModelUsage] = {}
    for model, bucket in by_model.items():
        if not isinstance(bucket, dict):
            continue
        fields: dict[str, Any] = {}
        for key in _MODEL_TOKEN_KEYS:
            value = bucket.get(key)
            if value is None:
                continue
            try:
                fields[key] = int(value)
            except (TypeError, ValueError):
                continue
        cost = _priced_cost_for_display(bucket)
        if cost is not None:
            fields["total_cost_usd"] = cost
        result[model] = ModelUsage(**fields)
    return result or None


def _coerce_cumulative_field(
    data: dict[str, Any],
    key: str,
    *,
    numeric: bool,
) -> float | int | None:
    """
    Read and validate an optional cumulative usage field from event data.

    :param data: The ``external_session_usage`` event ``data`` dict.
    :param key: Field name, e.g. ``"cumulative_input_tokens"``.
    :param numeric: When ``True`` accept any finite non-negative number
        (cost); when ``False`` require a finite non-negative int (token
        counts).
    :returns: The validated value, or ``None`` when the key is absent.
    :raises OmnigentError: When present but the wrong type / negative /
        non-finite (``NaN`` / ``inf`` — which the monotonic ``max(old,
        new)`` clamp downstream would otherwise latch permanently).
    """
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OmnigentError(
            f"external_session_usage data.{key} must be a finite non-negative "
            f"{'number' if numeric else 'int'}",
            code=ErrorCode.INVALID_INPUT,
        )
    if (not numeric and not isinstance(value, int)) or not math.isfinite(value) or value < 0:
        raise OmnigentError(
            f"external_session_usage data.{key} must be a finite non-negative "
            f"{'number' if numeric else 'int'}",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


async def _persist_external_model_change(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist and broadcast the model the harness reports it is running.

    Mirrors a harness-side model report — the launch's own model, or a
    ``/model`` change made inside the pane — onto the Omnigent session:
    writes ``reported_model`` VERBATIM (the harness's own spelling,
    never collapsed to a picker alias) so the value survives reload,
    and publishes a ``session.model`` SSE event so every surface
    re-renders from it. The user's request (``model_override``) is
    deliberately untouched: requests and reports are separate roles,
    and only reports are ever displayed. Unlike the PATCH path
    (:func:`update_session`), this does NOT forward a ``model_change``
    back to the runner — the terminal is already on the model, so
    re-injecting ``/model`` would loop.

    No-ops (no write, no event) when the reported model already equals
    the persisted ``reported_model`` — the steady state between real
    changes, since forwarders re-observe on every poll.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id`` (read at the route
        boundary); ``conv.reported_model`` is the dedupe baseline.
    :param body: External model-change event body. ``data.model`` must
        be a non-empty string — the harness's verbatim model, e.g.
        ``"claude-opus-4-8[1m]"`` or ``"gpt-5.6-luna"``.
    :param conversation_store: Store used to upsert ``reported_model``.
    :raises OmnigentError: If ``data.model`` is missing or not a
        non-empty string.
    """
    raw_model = body.data.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise OmnigentError(
            "external_model_change requires data.model to be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    model = concrete_reported_model(raw_model)
    if model is not None and conv.inference_snapshot is not None:
        from omnigent.inference_config import binding_for_harness

        snapshot = conv.inference_snapshot
        binding = binding_for_harness(snapshot["runtime_config"], snapshot["harness"])
        allowed = binding.model_allowlist if binding is not None else None
        if allowed is not None and model not in allowed:
            prefixes = {
                "opencode-native": ("omnigent/",),
                "pi-native": ("omnigent/", "omnigent-openai/", "omnigent-completions/"),
            }.get(snapshot["harness"], ())
            model = next(
                (
                    model.removeprefix(p)
                    for p in prefixes
                    if model.startswith(p) and model.removeprefix(p) in allowed
                ),
                model,
            )
    if model is None or conv.reported_model == model:
        return
    await asyncio.to_thread(
        conversation_store.update_conversation,
        session_id,
        reported_model=model,
    )
    event = SessionModelEvent(
        type="session.model",
        conversation_id=session_id,
        model=model,
    )
    session_stream.publish(session_id, event.model_dump())


async def _persist_external_session_title(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist and broadcast a session rename made inside the terminal.

    Mirrors a ``/rename`` typed into a claude-native session's Claude Code
    pane onto the Omnigent session: writes ``title`` so the new name
    survives reload and publishes a ``session.title`` SSE event so the
    web session list updates live.

    The rename is authoritative — an operator typing ``/rename`` is an
    explicit act, so it overwrites whatever title the session currently
    carries, including one set from the web UI. This is why it uses a
    plain ``update_conversation`` rather than the seed-only
    compare-and-swap behind ``POST /sessions/{id}/auto-title``, which
    exists to stop an *automatic* titler from clobbering a human's name.

    No-ops (no write, no event) when the title already matches, so a
    forwarder that re-sends after a cursor rewind, or a rename echoing
    back a name the web UI just set, costs nothing.

    Declined for child sessions, whose titles are structural rather than
    display text: ``sys_session_send`` writes them as ``"<agent>:<label>"``
    and the sub-agent tooling parses them back apart. That also covers the
    legacy ``:closed:`` title marker, which only ever lands on a child row
    (both writers reject a non-sub-agent title).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id`` (read at the route
        boundary); ``conv.title`` is the dedupe baseline.
    :param body: External title event body. ``data.title`` must be a
        non-empty single-line string, e.g. ``"auth-refactor"``.
    :param conversation_store: Store used to upsert ``title``.
    :raises OmnigentError: If ``data.title`` is not a non-empty single line
        within the user title length limit.
    """
    raw_title = body.data.get("title")
    # Newlines are rejected outright rather than folded into spaces — a
    # multi-line title means the sender is confused, not that it wants one
    # long line. Mirrors ``POST /sessions/{id}/auto-title``.
    if not isinstance(raw_title, str) or "\n" in raw_title or "\r" in raw_title:
        raise OmnigentError(
            "external_session_title requires data.title to be a single-line string",
            code=ErrorCode.INVALID_INPUT,
        )
    title = " ".join(raw_title.split())
    if not title:
        raise OmnigentError(
            "external_session_title requires data.title to be non-empty",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(title) > USER_SESSION_TITLE_MAX_CHARS:
        raise OmnigentError(
            f"external_session_title requires data.title to be at most "
            f"{USER_SESSION_TITLE_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    if conv.parent_conversation_id is not None:
        return
    if conv.title == title:
        return
    await asyncio.to_thread(
        conversation_store.update_conversation,
        session_id,
        title=title,
    )
    session_triggers.notify("session.renamed", session_id)
    event = SessionTitleEvent(
        type="session.title",
        conversation_id=session_id,
        title=title,
    )
    session_stream.publish(session_id, event.model_dump())


def _is_acp_executor_harness(harness: str | None) -> bool:
    """Whether *harness* runs on the ACP executor: ``acp:<slug>`` agents and builtin ACP rows."""
    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
    from omnigent.harness_aliases import canonicalize_harness

    canonical = canonicalize_harness(harness) or harness
    return canonical == "acp" or canonical in ACP_CLI_HARNESSES


def _persist_external_model_options(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
) -> None:
    """
    Record the model catalog a harness reported.

    Sourced from the harness's live model registry (pi-native:
    ``ctx.modelRegistry.getAvailable()``; an ACP agent: the models it
    advertised in ``session/new``), so it reflects the models the harness
    actually loaded no matter how it authenticated — an Omnigent-configured
    provider OR the harness's own login. This is why the pi picker populates
    even in the ``/login`` path, where no ``models.json`` is written into the
    bridge dir for a file-read to find.

    Gated to pi-native and ACP sessions: only :func:`_fetch_model_options`
    *serves* this cache for those, so accepting a push from any other session
    would just leave a stray cache entry alive until teardown. An unchanged list
    returns before the harness lookup.

    Stores into :data:`_pushed_model_options_cache` (which a browser reload
    does NOT clear — the extension only pushes on session start) and publishes
    ``session.model_options`` so open clients re-read the snapshot. An empty
    list is cached as an authoritative clear so host recovery cannot refill it.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row whose labels identify the wrapper.
    :param body: External model-options event body. ``data.models`` must be a
        list of ``{"id": str, ...}`` objects.
    :raises OmnigentError: If the session is neither pi-native nor ACP, or
        ``data.models`` is missing or malformed.
    """
    raw_models = body.data.get("models")
    if not isinstance(raw_models, list):
        raise OmnigentError(
            "external_model_options requires data.models to be a list",
            code=ErrorCode.INVALID_INPUT,
        )
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_models:
        model_id = raw.get("id") if isinstance(raw, dict) else None
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)
        display = raw.get("displayName") if isinstance(raw, dict) else None
        options.append(
            {
                "id": model_id,
                "displayName": display if isinstance(display, str) and display else model_id,
                "isDefault": bool(raw.get("isDefault", False)) if isinstance(raw, dict) else False,
            }
        )
    if _pushed_model_options_cache.get(session_id) == options:
        return
    wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
    if wrapper != _PI_NATIVE_WRAPPER_LABEL_VALUE and (
        wrapper is not None or not _is_acp_executor_harness(_resolve_harness(conv))
    ):
        raise OmnigentError(
            "external_model_options is only accepted for pi-native and ACP sessions",
            code=ErrorCode.INVALID_INPUT,
        )
    _pushed_model_options_cache[session_id] = options
    _publish_model_options(session_id)


def _validate_external_reasoning_effort(body: SessionEventInput) -> str | None:
    """
    Validate a terminal-observed reasoning-effort payload.

    :param body: External effort-change event body. ``data.reasoning_effort``
        must be present and either ``None`` or a supported effort string, e.g.
        ``"medium"``.
    :returns: Normalized effort string, or ``None`` when the terminal cleared
        to its default effort.
    :raises OmnigentError: If the payload is missing or unsupported.
    """
    if "reasoning_effort" not in body.data:
        raise OmnigentError(
            "external_reasoning_effort_change requires data.reasoning_effort",
            code=ErrorCode.INVALID_INPUT,
        )
    raw_effort = body.data["reasoning_effort"]
    if raw_effort is None:
        return None
    if not isinstance(raw_effort, str) or not raw_effort.strip():
        raise OmnigentError(
            "external_reasoning_effort_change requires data.reasoning_effort "
            "to be a non-empty string or null",
            code=ErrorCode.INVALID_INPUT,
        )
    effort = raw_effort.strip()
    try:
        return validate_effort(effort, "session metadata", EFFORT_VALUES)
    except ValueError as exc:
        raise OmnigentError(
            f"invalid reasoning_effort: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


class _LiveSettingsChange:
    """Orders one session's live effort/model changes and records writes made meanwhile."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self._position = 0
        # Setting → (position, value) of the latest write by another request.
        self._writes: dict[str, tuple[int, str | None]] = {}

    def note_write(self, key: str, value: str | None) -> None:
        """Record another request's write, or a terminal report, of *key*."""
        self._position += 1
        self._writes[key] = (self._position, value)

    def position(self) -> int:
        """Return the position that later writes are ordered after."""
        return self._position

    def restore_target(
        self, key: str, previous: str | None, *, began: int, saved: int
    ) -> tuple[bool, str | None]:
        """Return whether a refused change may restore *key*, and the value to restore.

        A write after the change was saved is a newer selection, so it stays. One
        between the change's start and its save is what the change replaced.
        """
        position, value = self._writes.get(key, (0, None))
        if position > saved:
            return False, None
        return True, value if position > began else previous


# Live forwards run on the replica that holds the session's runner, so this
# process-local registry orders them; weak values drop sessions with no change.
# custom-lint: disable-next=workspace-scoped-cache -- session ids are globally unique
_live_settings_changes: weakref.WeakValueDictionary[str, _LiveSettingsChange] = (
    weakref.WeakValueDictionary()
)


def _live_settings_change(session_id: str) -> _LiveSettingsChange:
    """Return the live settings change for *session_id*, starting one if none is active."""
    change = _live_settings_changes.get(session_id)
    if change is None:
        change = _live_settings_changes[session_id] = _LiveSettingsChange()
    return change


def _note_settings_write(session_id: str, values: Mapping[str, str | None]) -> None:
    """Record settings another request wrote while a live change may be active."""
    change = _live_settings_changes.get(session_id)
    if change is not None:
        for key, value in values.items():
            change.note_write(key, value)


async def _persist_external_reasoning_effort_change(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist and broadcast a reasoning-effort switch made inside the terminal.

    Mirrors a native-terminal thinking-level change onto the Omnigent session.
    Unlike the public PATCH path, this deliberately does NOT forward an
    ``effort_change`` back to the runner: the terminal is already on that
    effort, so re-injecting it would loop.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id`` at the route boundary.
    :param body: External effort-change event body.
    :param conversation_store: Store used to update ``reasoning_effort``.
    :returns: None.
    """
    effort = _validate_external_reasoning_effort(body)
    if conv.reasoning_effort == effort:
        # The terminal still reports what it runs when the saved value matches.
        _note_settings_write(session_id, {"reasoning_effort": effort})
        return
    await asyncio.to_thread(
        conversation_store.update_conversation,
        session_id,
        reasoning_effort=effort,
        _unset_reasoning_effort=effort is None,
    )
    _note_settings_write(session_id, {"reasoning_effort": effort})
    event = SessionReasoningEffortEvent(
        type="session.reasoning_effort",
        conversation_id=session_id,
        reasoning_effort=effort,
    )
    session_stream.publish(session_id, event.model_dump())


async def _persist_external_codex_collaboration_mode_change(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist Codex's collaboration mode kind as an internal session label.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id`` at the route boundary.
    :param body: External Codex mode-change event body. ``data.mode`` must be
        ``"default"`` or ``"plan"``.
    :param conversation_store: Store used to upsert the mode label.
    :returns: None.
    :raises OmnigentError: If ``data.mode`` is missing or unsupported.
    """
    raw_mode = body.data.get("mode")
    if not isinstance(raw_mode, str) or not raw_mode.strip():
        raise OmnigentError(
            "external_codex_collaboration_mode_change requires data.mode to be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    mode = raw_mode.strip()
    if mode not in _CODEX_NATIVE_COLLABORATION_MODES:
        raise OmnigentError(
            "external_codex_collaboration_mode_change requires data.mode in "
            f"{sorted(_CODEX_NATIVE_COLLABORATION_MODES)}; got {mode!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    if conv.labels.get(_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY) == mode:
        return
    await asyncio.to_thread(
        conversation_store.set_labels,
        session_id,
        {_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY: mode},
    )
    _publish_collaboration_mode(session_id, mode)


async def _persist_external_permission_mode_change(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist a pane-observed claude-native permission mode as a session label.

    For ordinary sessions a pane report is not an owner action. It may update the displayed mode,
    report ``unknown`` after the debounce, and persist a downgrade to a safe
    mode (``default``/``plan``). It never writes the owner launch memory or an
    approval-skipping launch mode, which only an authenticated owner action
    grants. A failed revision compare-and-set raises a conflict so the forwarder
    retries, and the launch-args write re-reads the row first.
    Identity roles persist only observed narrowing of their stored approval-asking mode.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id`` at the route boundary.
    :param body: Event body; ``data.permission_mode`` must be ``unknown`` or a
        mode the pane footer can report (the switchable modes plus ``bypassPermissions``).
    :param conversation_store: Store used to upsert the mode label.
    :returns: None.
    :raises OmnigentError: If ``data.permission_mode`` is missing or unsupported,
        or the stored mode changed under the report (a retryable conflict).
    """
    raw_mode = body.data.get("permission_mode")
    if not isinstance(raw_mode, str) or not raw_mode.strip():
        raise OmnigentError(
            "external_permission_mode_change requires data.permission_mode "
            "to be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    mode = raw_mode.strip()
    if mode != "unknown" and mode not in _CLAUDE_NATIVE_READABLE_PERMISSION_MODES:
        raise OmnigentError(
            "external_permission_mode_change requires data.permission_mode in "
            f"{sorted(_CLAUDE_NATIVE_READABLE_PERMISSION_MODES)}; got {mode!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_MODE_LABEL_KEY,
        role_observed_permission_args,
        role_permission_args,
        role_relaunch_args,
        role_requires_approval,
    )

    if role_requires_approval(conv.labels):
        # ``unknown`` is not a launch mode; the role's stored args are still validated.
        if mode != "unknown":
            role_permission_args("claude-native", mode)
        role_relaunch_args("claude-native", conv.labels, conv.terminal_launch_args)

    # Legacy forwarders omit provenance; their reports may be passive startup
    # observations, so only explicitly observed transitions add a launch flag.
    initial_observation = body.data.get("initial_observation", True)
    if not isinstance(initial_observation, bool):
        raise OmnigentError(
            "external_permission_mode_change requires data.initial_observation to be a boolean",
            code=ErrorCode.INVALID_INPUT,
        )
    if mode == "unknown":
        if conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY) != mode:
            changed = await asyncio.to_thread(
                conversation_store.set_labels_if_match,
                session_id,
                {
                    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: conv.labels.get(
                        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY
                    ),
                    _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY: conv.labels.get(
                        _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY
                    ),
                },
                {
                    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: mode,
                    _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY: secrets.token_hex(16),
                },
            )
            if not changed:
                raise OmnigentError(
                    "external_permission_mode_change was based on a stale mode; retry",
                    code=ErrorCode.CONFLICT,
                )
            _publish_permission_mode(session_id, mode)
        return
    # Observations may narrow a role; only the owner picker may persist escalation.
    merged_args = _merge_claude_permission_launch_args(
        conv.terminal_launch_args,
        mode,
        add_if_missing=not initial_observation,
    )
    identity_role = (
        PROJECT_IDENTITY_LABEL_KEY in conv.labels and conv.parent_conversation_id is None
    )
    if identity_role:
        merged_args = role_observed_permission_args(
            "claude-native", conv.labels, conv.terminal_launch_args, mode
        )
    labels_to_set: dict[str, str] = {
        _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY: secrets.token_hex(16)
    }
    if identity_role and merged_args != conv.terminal_launch_args:
        labels_to_set[_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY] = mode
        labels_to_set[ROLE_PERMISSION_MODE_LABEL_KEY] = mode
    if conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY) != mode:
        labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY] = mode
    changed = await asyncio.to_thread(
        conversation_store.set_labels_if_match,
        session_id,
        {
            _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: conv.labels.get(
                _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY
            ),
            _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY: conv.labels.get(
                _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY
            ),
        },
        labels_to_set,
    )
    if not changed:
        raise OmnigentError(
            "external_permission_mode_change was based on a stale mode; retry",
            code=ErrorCode.CONFLICT,
        )
    if conv.terminal_launch_args != merged_args:
        # Re-read after the label commit so args derived from the pre-commit
        # snapshot cannot overwrite a newer owner selection.
        fresh = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if fresh is None or fresh.terminal_launch_args != conv.terminal_launch_args:
            merged_args = conv.terminal_launch_args
    if conv.terminal_launch_args != merged_args:
        await asyncio.to_thread(
            conversation_store.update_conversation_with_changes,
            session_id,
            terminal_launch_args=merged_args,
        )
    if _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in labels_to_set:
        _publish_permission_mode(session_id, mode)


async def _persist_external_codex_approval_mode_change(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """Persist a Codex-observed approval change (from a TUI ``/permissions`` switch).

    The forwarder posts two things it saw in ``thread/settings/updated``:
    ``terminal_launch_args`` (the create/fork/resume vocabulary, merged into the
    row) and ``approval_mode`` (the runtime ``/permissions`` preset, stamped on
    the read-back label + published live so the web picker tracks the TUI). Both
    are optional but at least one must be present.
    """
    raw_args = body.data.get("terminal_launch_args")
    raw_mode = body.data.get("approval_mode")
    if raw_args is None and raw_mode is None:
        raise OmnigentError(
            "external_codex_approval_mode_change requires data.terminal_launch_args "
            "or data.approval_mode",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
        role_codex_report_args,
        role_observed_permission_args,
        role_permission_args,
        role_relaunch_args,
        role_requires_approval,
    )
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

    is_role = role_requires_approval(conv.labels)
    if is_role and raw_mode is not None:
        role_permission_args("codex-native", raw_mode)
        if (
            raw_args is None
            and PROJECT_IDENTITY_LABEL_KEY in conv.labels
            and conv.parent_conversation_id is None
        ):
            raw_args = role_permission_args("codex-native", raw_mode)

    terminal_launch_args = conv.terminal_launch_args
    if raw_args is not None:
        if not isinstance(raw_args, list):
            raise OmnigentError(
                "external_codex_approval_mode_change data.terminal_launch_args must be a list",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            permission_args = _validate_terminal_launch_args(raw_args)
            if is_role:
                permission_args = role_codex_report_args(conv.labels, permission_args or [])
                role_relaunch_args("codex-native", conv.labels, conv.terminal_launch_args)
            terminal_launch_args = _validate_terminal_launch_args(
                _merge_codex_permission_launch_args(
                    conv.terminal_launch_args, permission_args or []
                )
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if is_role:
            terminal_launch_args = role_relaunch_args(
                "codex-native", conv.labels, terminal_launch_args
            )
            if PROJECT_IDENTITY_LABEL_KEY in conv.labels and conv.parent_conversation_id is None:
                observed_mode = next(
                    mode
                    for mode, canonical in PERMISSION_LAUNCH_ARGS["codex-native"].items()
                    if canonical == terminal_launch_args
                )
                terminal_launch_args = role_observed_permission_args(
                    "codex-native", conv.labels, conv.terminal_launch_args, observed_mode
                )
        if conv.terminal_launch_args != terminal_launch_args:
            if is_role:
                changed = await asyncio.to_thread(
                    conversation_store.set_labels_if_match,
                    session_id,
                    {},
                    {},
                    terminal_launch_args=terminal_launch_args,
                    expected_terminal_launch_args=conv.terminal_launch_args,
                )
                if not changed:
                    return
            else:
                await asyncio.to_thread(
                    conversation_store.update_conversation,
                    session_id,
                    terminal_launch_args=terminal_launch_args,
                )
    identity_role = (
        PROJECT_IDENTITY_LABEL_KEY in conv.labels and conv.parent_conversation_id is None
    )
    launch_labels = {}
    if identity_role and ROLE_PERMISSION_CONFIG_LABEL_KEY in conv.labels and raw_args is not None:
        for mode, canonical in PERMISSION_LAUNCH_ARGS["codex-native"].items():
            if canonical == terminal_launch_args:
                launch_labels[ROLE_PERMISSION_MODE_LABEL_KEY] = mode
                break
    if raw_mode is None:
        if launch_labels and any(
            conv.labels.get(key) != value for key, value in launch_labels.items()
        ):
            await asyncio.to_thread(conversation_store.set_labels, session_id, launch_labels)
        return
    if raw_mode not in CODEX_NATIVE_PERMISSION_VALUES:
        raise OmnigentError(
            "external_codex_approval_mode_change data.approval_mode must be one of "
            f"{sorted(CODEX_NATIVE_PERMISSION_VALUES)}; got {raw_mode!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    if conv.labels.get(_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY) == raw_mode and all(
        conv.labels.get(key) == value for key, value in launch_labels.items()
    ):
        return
    await asyncio.to_thread(
        conversation_store.set_labels,
        session_id,
        {_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY: raw_mode, **launch_labels},
    )
    _publish_codex_approval_mode(session_id, raw_mode)


def _merge_codex_permission_launch_args(
    existing_args: Sequence[str] | None,
    permission_args: Sequence[str],
) -> list[str]:
    """Replace Codex permission arguments while preserving other launch args."""
    return [*without_codex_permission_args(existing_args), *permission_args]


def _strip_claude_permission_launch_arg(args: list[str]) -> tuple[list[str], bool]:
    """
    Drop every permission-mode selector from Claude launch args.

    Removes ``--permission-mode`` (space- or ``=``-joined) and the standalone
    ``--dangerously-skip-permissions``, which Claude treats as
    ``--permission-mode bypassPermissions``; leaving that flag next to a pinned
    mode would resume the session in bypass under a restricted label.

    :param args: Launch args, e.g. ``["--model", "opus", "--permission-mode", "plan"]``.
    :returns: The remaining args in order, and whether a selector was present.
    """
    stripped: list[str] = []
    had_flag = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--dangerously-skip-permissions":
            had_flag = True
            index += 1
            continue
        if arg == "--permission-mode":
            had_flag = True
            index += 1
            if index < len(args) and not args[index].startswith("-"):
                index += 1
            continue
        if arg.startswith("--permission-mode="):
            had_flag = True
            index += 1
            continue
        stripped.append(arg)
        index += 1
    return stripped, had_flag


def _claude_native_args_pin_mode(args: list[str] | None) -> str | None:
    """Return the mode Claude Code launches in with *args*, using the launcher's parser."""
    from omnigent.harnesses.claude_native.bridge import (  # noqa: FlagLocalImports
        claude_launch_permission_mode,
    )

    return claude_launch_permission_mode(args)


def _claude_native_owner_mode_from_args(args: list[str] | None) -> str | None:
    """Return the approval-skipping or auto-accept mode explicitly selected in args, if any."""
    mode = _claude_native_args_pin_mode(args)
    return mode if mode in _CLAUDE_NATIVE_OWNER_PERMISSION_MODES else None


def _labels_with_remembered_launch_mode(
    labels: dict[str, str] | None, args: list[str] | None, *, explicitly_selected: bool
) -> dict[str, str] | None:
    """
    Merge the remembered owner mode into a create's label map.

    Only a trusted owner-controlled choice can create launch memory; launch
    args alone do not establish it.

    :param labels: The create's label map, or ``None``.
    :param args: The create's validated launch args.
    :param explicitly_selected: Whether the request supplied the choice.
    :returns: The merged label map, or ``None`` when both are empty.
    """
    merged = dict(labels or {})
    merged.pop(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY, None)
    owner_mode = _claude_native_owner_mode_from_args(args) if explicitly_selected else None
    if owner_mode is not None:
        merged[_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY] = owner_mode
    return merged or None


def _remembered_claude_continuation_mode(
    labels: dict[str, str], args: list[str] | None
) -> str | None:
    """Keep continuation provenance only while the source args still pin that mode."""
    mode = labels.get(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY)
    return mode if mode and _claude_native_owner_mode_from_args(args) == mode else None


def _claude_launch_memory_labels_for_mode(conv: Conversation, mode: str) -> dict[str, str] | None:
    """Remember a confirmed owner selection, clearing memory for safe modes."""
    wanted = mode if mode in _CLAUDE_NATIVE_OWNER_PERMISSION_MODES else ""
    current = conv.labels.get(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY) or ""
    return {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: wanted} if current != wanted else None


def _merge_claude_permission_launch_args(
    existing_args: list[str] | None,
    mode: str,
    *,
    add_if_missing: bool = False,
) -> list[str] | None:
    """Persist only a safe-mode downgrade observed in the pane.

    An observed mode other than ``default`` or ``plan`` never reaches the launch
    args: it is honored for the live session alone, and relaunching into it
    needs the owner's authenticated choice. ``add_if_missing`` is false for a
    startup observation, which must not pin a mode the owner never selected.

    :param existing_args: Current launch args, or ``None``.
    :param mode: Observed permission mode, e.g. ``"plan"``.
    :param add_if_missing: Whether a mode selection requires adding the flag.
    :returns: Updated args preserving other flags, or the unchanged input.
    """
    if mode not in {"default", "plan"}:
        return existing_args
    stripped, had_flag = _strip_claude_permission_launch_arg(list(existing_args or ()))
    if not had_flag and not add_if_missing:
        return existing_args
    return [*stripped, "--permission-mode", mode]


def _claude_args_without_permission_mode(args: list[str] | None) -> list[str]:
    """
    Claude launch args with permission-mode selectors removed, for comparing two sets.

    Everything from an ``--`` option terminator on is positional text, so it
    is kept exactly as stored.

    :param args: Stored launch args, e.g. ``["--permission-mode", "plan", "--", "hi"]``.
    :returns: The args without selectors, e.g. ``["--", "hi"]``.
    """
    stored = list(args or ())
    end = stored.index("--") if "--" in stored else len(stored)
    options, _ = _strip_claude_permission_launch_arg(stored[:end])
    return [*options, *stored[end:]]


def _drop_claude_launch_args_from_another_host(
    conversation_store: ConversationStore, conv: Conversation
) -> Conversation:
    """
    Drop launch args a Claude Code fork still carries from its source when bound elsewhere.

    Stored launch args can name files on the machine that started the session
    (an ``--mcp-config`` path, say), and Claude exits at startup when one is
    missing. A fork's args are still its source's when they match the source's
    apart from the permission mode; on any other host they are dropped. Args
    that differ are the fork's own and are kept. The permission mode is rebuilt
    from the session's label, never read out of the args.

    :param conversation_store: Store holding the session and its source.
    :param conv: The session row as just bound, with its stored ``host_id``.
    :returns: The session row, updated when its args were dropped.
    """
    from omnigent.runner.routing import routing_host_id  # noqa: FlagLocalImports

    source_id = conv.labels.get(FORK_SOURCE_LABEL_KEY)
    if (
        not source_id
        or conv.host_id is None
        or conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) != _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE
    ):
        return conv
    copied = _claude_args_without_permission_mode(conv.terminal_launch_args)
    if not copied:
        return conv
    source = conversation_store.get_conversation(source_id)
    if source is None:
        return conv
    source_args = _claude_args_without_permission_mode(source.terminal_launch_args)
    # A side chat shares its source's runner without a host binding of its own.
    source_host_id = routing_host_id(source, conversation_store)
    if copied != source_args or source_host_id is None or source_host_id == conv.host_id:
        return conv
    # The pane's observed mode can only lower the rebuilt mode. An approval-skipping
    # mode comes from owner memory that matches the stored args, or from the stored
    # args alone when no memory exists.
    observed = conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
    stored_mode = _claude_native_args_pin_mode(conv.terminal_launch_args)
    remembered = conv.labels.get(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY)
    memory_absent = _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY not in conv.labels
    if observed in {"default", "plan"}:
        mode: str | None = observed
    elif (
        remembered
        and remembered in _CLAUDE_NATIVE_PERMISSION_MODES
        and remembered == _claude_native_owner_mode_from_args(conv.terminal_launch_args)
    ):
        mode = remembered
    elif (memory_absent and stored_mode in {"auto", "acceptEdits"}) or stored_mode in {
        "default",
        "plan",
    }:
        mode = stored_mode
    else:
        mode = None
    kept: list[str] = ["--permission-mode", mode] if mode is not None else []
    # Absent memory is not revoked: an explicit revocation would turn a retained legacy
    # auto or acceptEdits into default. Any other rebuild clears the memory so a grant
    # never outlives the args it matches.
    keeps_memory = mode is not None and mode == remembered
    result = conversation_store.update_conversation_with_changes(
        conv.id,
        terminal_launch_args=kept,
        label_updates=(
            {}
            if keeps_memory or memory_absent
            else {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: ""}
        ),
    )
    return (result.conversation if result is not None else None) or conv


def _pin_claude_permission_launch_args(
    existing_args: list[str] | None,
    mode: str,
) -> list[str]:
    """
    Set ``--permission-mode`` to ``mode`` in Claude launch args, adding it when absent.

    For a switch the user made deliberately (the web picker, confirmed by the
    runner) the mode must survive a cold resume even when the session was
    created without the flag: the launcher rebuilds Claude's args from
    ``terminal_launch_args`` alone and never reads the mode label, so a
    label-only record reopens the session in Claude's default (manual) mode.
    Pinning ``"default"`` is a deliberate choice of Claude's manual mode and
    overrides a ``permissions.defaultMode`` in the user's settings on relaunch.

    :param existing_args: Current launch args, e.g. ``["--model", "opus"]`` or ``None``.
    :param mode: Runner-confirmed mode, e.g. ``"auto"``.
    :returns: The args with exactly one trailing ``--permission-mode <mode>``.
    """
    stripped, _ = _strip_claude_permission_launch_arg(list(existing_args or ()))
    return [*stripped, "--permission-mode", mode]


async def _handle_external_session_todos(
    session_id: str,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist and broadcast a todo-list update from a native forwarder.

    Sent by the claude-native forwarder (from ``TodoWrite``) and the
    codex-native forwarder (from Codex plan updates); the panel is
    harness-agnostic.

    Store the latest display snapshot before updating SSE clients. A replacement
    Server can recover it without waking the harness.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param body: The ``external_session_todos`` event body. Must have
        ``data.todos`` as a list of todo dicts, e.g.
        ``[{"content": "Fix bug", "status": "in_progress", "activeForm": "Fixing the bug"}]``.
    :raises OmnigentError: When ``data.todos`` is missing or not a list.
    """
    todos = body.data.get("todos")
    if not isinstance(todos, list):
        raise OmnigentError(
            "external_session_todos requires data.todos to be a list",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        validated = validate_session_todos(todos)
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    persisted = await asyncio.to_thread(
        conversation_store.set_session_todos, session_id, validated
    )
    if not persisted:
        return
    await record_todo_markers(
        conversation_store, session_id, persisted.previous, validated, update_id=persisted.id
    )
    event = SessionTodosEvent(
        type="session.todos",
        conversation_id=session_id,
        todos=validated,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_external_conversation_item(
    session_id: str,
    item: ConversationItem,
    cleared_pending_id: str | None = None,
    message_id: str | None = None,
) -> None:
    """
    Broadcast a terminal-observed conversation item.

    User messages use ``session.input.consumed`` so the web UI renders
    them exactly like local/composer messages. Assistant/tool-side
    items use ``response.output_item.done`` because they are already
    completed records from Claude's transcript, not token deltas from
    an active Omnigent task.

    :param session_id: Session/conversation identifier.
    :param item: Persisted conversation item.
    :param cleared_pending_id: For a native user message or slash command,
        the id of the optimistic pending-input entry the caller drained for
        it (so clients drop that bubble by id), or ``None``. The drain happens
        at the persist site — see :func:`_persist_external_conversation_item`
        — because it also folds the entry's file blocks into the durable
        item before append.
    :param message_id: Optional live-preview stream finalized by this item.
    :returns: None.
    """
    if item.type == "message" and isinstance(item.data, MessageData):
        if item.data.role == "user":
            _publish_input_consumed(session_id, item, cleared_pending_id=cleared_pending_id)
            return
        if item.data.is_meta:
            # Hidden context on a non-user message has no live rendering
            # path that filters on the flag, so keep it off the stream.
            return
    if (
        item.type == "message"
        and isinstance(item.data, MessageData)
        and item.data.role == "assistant"
    ):
        inflight_text.retire_native_previews(session_id)
    event = OutputItemDoneEvent(type="response.output_item.done", item=item.to_api_dict())
    payload = event.model_dump()
    if message_id is not None:
        payload["message_id"] = message_id
    if item.type == _SLASH_COMMAND_TYPE:
        # A command has no consumed receipt, so its item names the queued entry it
        # settles: ``None`` when no client queued it (typed in the terminal).
        payload["cleared_pending_id"] = cleared_pending_id
    session_stream.publish(session_id, payload)


def _publish_external_output_text_delta(session_id: str, body: SessionEventInput) -> None:
    """
    Broadcast a terminal-observed assistant text delta.

    Terminal-backed integrations can observe streaming output before
    their completed transcript item is available. This publishes the
    standard Responses-style text-delta SSE event without persisting
    anything; the final assistant message is persisted separately when
    the integration posts ``external_conversation_item``.

    The optional ``message_id`` / ``index`` / ``final`` fields are
    carried through when present (native live streaming) and
    omitted otherwise — ``exclude_none`` keeps the wire shape identical
    to in-process task streaming for callers that don't set them.

    :param session_id: Session/conversation identifier.
    :param body: ``POST /events`` body whose type is
        :data:`_EXTERNAL_OUTPUT_TEXT_DELTA_TYPE`.
    :returns: None.
    :raises OmnigentError: If ``data.delta`` is not a string, or any
        provided ``message_id`` / ``index`` / ``final`` has the wrong
        type.
    """
    delta = body.data.get("delta")
    if not isinstance(delta, str):
        raise OmnigentError(
            "external_output_text_delta requires string data.delta",
            code=ErrorCode.INVALID_INPUT,
        )
    message_id = body.data.get("message_id")
    if message_id is not None and not isinstance(message_id, str):
        raise OmnigentError(
            "external_output_text_delta data.message_id must be a string",
            code=ErrorCode.INVALID_INPUT,
        )
    index = body.data.get("index")
    # ``bool`` is an ``int`` subclass; reject it explicitly so a stray
    # boolean index is a loud error rather than a silent 0/1.
    if index is not None and (not isinstance(index, int) or isinstance(index, bool)):
        raise OmnigentError(
            "external_output_text_delta data.index must be an integer",
            code=ErrorCode.INVALID_INPUT,
        )
    final = body.data.get("final")
    if final is not None and not isinstance(final, bool):
        raise OmnigentError(
            "external_output_text_delta data.final must be a boolean",
            code=ErrorCode.INVALID_INPUT,
        )
    event = OutputTextDeltaEvent(
        type="response.output_text.delta",
        delta=delta,
        message_id=message_id,
        index=index,
        final=final,
    )
    session_stream.publish(session_id, event.model_dump(exclude_none=True))


def _publish_external_tool_output_delta(session_id: str, body: SessionEventInput) -> None:
    """Broadcast a terminal-observed function-call output delta.

    :param session_id: Session/conversation identifier.
    :param body: Event body containing string ``call_id`` and ``delta`` values.
    :returns: None.
    :raises OmnigentError: If either required value is missing or not a string.
    """
    call_id = body.data.get("call_id")
    delta = body.data.get("delta")
    if not isinstance(call_id, str) or not call_id:
        raise OmnigentError(
            "external_tool_output_delta requires non-empty string data.call_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(delta, str):
        raise OmnigentError(
            "external_tool_output_delta requires string data.delta",
            code=ErrorCode.INVALID_INPUT,
        )
    event = ToolOutputDeltaEvent(
        type="response.function_call_output.delta",
        call_id=call_id,
        delta=delta,
    )
    session_stream.publish(session_id, event.model_dump(exclude_none=True))


def _publish_external_output_reasoning_delta(session_id: str, body: SessionEventInput) -> None:
    """
    Broadcast a terminal-observed reasoning (chain-of-thought) delta.

    The reasoning analogue of :func:`_publish_external_output_text_delta`:
    terminal-backed integrations (the antigravity-native reader) observe a
    streaming ``thinking`` block before the completed assistant item exists. This
    publishes the standard reasoning SSE events the SPA already renders —
    ``response.reasoning.started`` once (when ``data.started`` is true, marking a
    new reasoning block) followed by ``response.reasoning_text.delta`` — without
    persisting anything. Reasoning has no completed conversation item; the block
    is finalized when the assistant message is persisted via
    ``external_conversation_item``.

    :param session_id: Session/conversation identifier.
    :param body: ``POST /events`` body whose type is
        :data:`_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE`.
    :returns: None.
    :raises OmnigentError: If ``data.delta`` is not a string, or ``data.started``
        is provided with a non-boolean type.
    """
    delta = body.data.get("delta")
    if not isinstance(delta, str):
        raise OmnigentError(
            "external_output_reasoning_delta requires string data.delta",
            code=ErrorCode.INVALID_INPUT,
        )
    started = body.data.get("started")
    if started is not None and not isinstance(started, bool):
        raise OmnigentError(
            "external_output_reasoning_delta data.started must be a boolean",
            code=ErrorCode.INVALID_INPUT,
        )
    if started:
        session_stream.publish(
            session_id,
            ReasoningStartedEvent(type="response.reasoning.started").model_dump(exclude_none=True),
        )
    event = ReasoningTextDeltaEvent(type="response.reasoning_text.delta", delta=delta)
    session_stream.publish(session_id, event.model_dump(exclude_none=True))


_VALID_ELICITATION_ACTIONS: tuple[str, ...] = ("accept", "decline", "cancel")
# Why a resolved event carries no verdict. ``"unanswered"``: the hook stopped
# waiting (a severed poll never re-parked, or the ask timed out) before anyone
# answered, so the prompt is gone rather than decided.
_VALID_ELICITATION_RESOLVED_REASONS: tuple[str, ...] = ("unanswered",)


def _publish_elicitation_resolved(
    session_id: str,
    elicitation_id: str,
    action: str | None = None,
    reason: str | None = None,
    *,
    pending_condition: Callable[[dict[str, Any] | None], bool] | None = None,
) -> None:
    """
    Universal "approval done" signal — single publish drives both
    sidebar (via :func:`pending_elicitations.record_publish` decrement)
    and the chat-side ``ApprovalCard`` flip on every live subscriber.
    Idempotent on duplicate emissions for the same id.

    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Correlation id, e.g. ``"elicit_abc123"``.
    :param action: Optional MCP verdict (``"accept"``/``"decline"``/
        ``"cancel"``) so downstream consumers — notably the
        sub-agent block notifier's parent resolution notice — can
        state how the gate was answered instead of leaving agents to
        guess. Omitted from the payload when unknown or not one of
        the three MCP actions.
    :param reason: Why there is no verdict, e.g. ``"unanswered"`` when
        the hook stopped waiting before anyone answered, so the card
        can say the prompt expired instead of implying someone resolved
        it. Omitted when unknown, not a recognised reason, or when a
        verdict is present — a verdict and a no-verdict reason are
        mutually exclusive on the wire.
    """
    payload: dict[str, Any] = {
        "type": "response.elicitation_resolved",
        "elicitation_id": elicitation_id,
    }
    if action in _VALID_ELICITATION_ACTIONS:
        payload["action"] = action
    elif reason in _VALID_ELICITATION_RESOLVED_REASONS:
        payload["reason"] = reason
    if pending_condition is None:
        session_stream.publish(session_id, payload)
    else:
        session_stream.publish(session_id, payload, pending_condition=pending_condition)


# switch for attributing deferred runner wakes to
# the responsible actor. On unless OMNIGENT_DEFERRED_WAKE_ACTOR is "0" (the runner reads the
# same variable); "0" restores the owner attribution and drops the forwarded resolver.
_DEFERRED_WAKE_ACTOR_ENV_VAR = "OMNIGENT_DEFERRED_WAKE_ACTOR"


def deferred_wake_actor_enforced() -> bool:
    """Whether deferred runner wakes are attributed to the actor responsible for them."""
    return os.environ.get(_DEFERRED_WAKE_ACTOR_ENV_VAR, "1").strip() != "0"


async def _forward_approval_to_runner(
    session_id: str,
    data: dict[str, Any],
    runner_router: RunnerRouter | None,
    *,
    resolved_by: str | None = None,
    conversation: Conversation | None = None,
    agents_by_id: Mapping[str, Agent] | None = None,
) -> bool:
    """
    Forward an approval verdict to the session's bound runner.

    Runner-side elicitations (policy approvals parked in the runner's
    ``_pending_approvals`` dict, scaffold dispatch) resolve when the
    canonical ``approval`` event reaches the runner's ``/events``. The
    server↔runner contract stays the ``approval`` event regardless of
    how the verdict arrived at the server (resolve URL or approval
    event). No-op when no runner is bound (in-process setups). HTTP
    errors are logged, not raised — a dead runner must not fail the
    caller's resolution (the server-side Future was already set).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param data: The approval payload to forward verbatim as the
        event ``data``, e.g. ``{"elicitation_id": "elicit_abc",
        "action": "accept"}``.
    :param runner_router: Router used to resolve the bound runner, or
        ``None`` in in-process setups (forward skipped).
    :param resolved_by: Authenticated user who resolved it, sent beside ``data``
        (which the client supplies) rather than inside it.
    :returns: Whether a runner confirmed receipt with a successful HTTP response.
    """
    conversation_arguments: dict[str, Any] = (
        {"conversation": conversation} if conversation is not None else {}
    )
    if agents_by_id is not None:
        conversation_arguments["agents_by_id"] = agents_by_id
    if data.get("action") in ("decline", "cancel"):
        runner_client = await _get_runner_client(
            session_id, runner_router, for_control=True, **conversation_arguments
        )
    else:
        runner_client = await _get_runner_client(
            session_id, runner_router, **conversation_arguments
        )
    if runner_client is None:
        return False
    try:
        response = await runner_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": _APPROVAL_TYPE,
                "data": data,
                **(
                    {"resolved_by": resolved_by}
                    if resolved_by and deferred_wake_actor_enforced()
                    else {}
                ),
            },
            timeout=10.0,
        )
        return 200 <= response.status_code < 300
    except (httpx.HTTPError, ConnectionError):
        _logger.exception(
            "Approval forward failed for %r",
            session_id,
            extra={"session_id": session_id},
        )
        return False


# ``conversation_items.response_id`` is ``String(64)``; a longer id fails the insert.
_EXTERNAL_RESPONSE_ID_MAX_LEN: Final[int] = 64


def _parse_external_assistant_message(
    body: SessionEventInput,
) -> tuple[str, str, str]:
    """
    Validate and unpack an external assistant-message event.

    :param body: ``POST /events`` body whose type is
        :data:`_EXTERNAL_ASSISTANT_MESSAGE_TYPE`.
    :returns: ``(agent_name, text, response_id)``.
    :raises OmnigentError: If required fields are missing or
        malformed.
    """
    agent_name = body.data.get("agent")
    if not isinstance(agent_name, str) or not agent_name.strip():
        raise OmnigentError(
            "external_assistant_message requires data.agent",
            code=ErrorCode.INVALID_INPUT,
        )
    text = body.data.get("text")
    if not isinstance(text, str) or not text:
        raise OmnigentError(
            "external_assistant_message requires non-empty data.text",
            code=ErrorCode.INVALID_INPUT,
        )
    response_id = body.data.get("response_id")
    if response_id is None:
        response_id = generate_task_id()
    if not isinstance(response_id, str) or not response_id.strip():
        raise OmnigentError(
            "external_assistant_message data.response_id must be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(response_id.strip()) > _EXTERNAL_RESPONSE_ID_MAX_LEN:
        raise OmnigentError(
            "external_assistant_message data.response_id must be at most "
            f"{_EXTERNAL_RESPONSE_ID_MAX_LEN} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return agent_name.strip(), text, response_id.strip()


async def _persist_external_assistant_message(
    session_id: str,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Persist and broadcast assistant text produced outside Omnigent tasks.

    The event is append-only conversation history. It intentionally
    bypasses the legacy persist path so mirroring a
    Claude terminal response does not create or steer an Omnigent
    agent task.

    :param session_id: Session/conversation identifier.
    :param body: External assistant-message event body.
    :param conversation_store: Store used to append the message.
    :returns: Store-assigned conversation item id.
    """
    agent_name, text, response_id = _parse_external_assistant_message(body)
    item = NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(
            role="assistant",
            agent=agent_name,
            content=[{"type": "output_text", "text": text}],
        ),
    )
    persisted_items = await asyncio.to_thread(conversation_store.append, session_id, [item])
    persisted = persisted_items[0]
    _publish_external_assistant_message(
        session_id,
        persisted,
        response_id=response_id,
        agent_name=agent_name,
    )
    return persisted.id


def _diagnose_external_error(data: ErrorData) -> ErrorData:
    """
    Attach the shared model-unavailable card to a bare forwarded provider error.

    Pi mirrors provider rejections verbatim (``Pi model error: 404 …``) with no
    next step; a harness that already classified its failure keeps its own card.
    """
    if data.level == "info" or data.title or data.cause or data.remediation:
        return data
    diagnosis = diagnose_model_unavailable(data.message)
    if diagnosis is None:
        return data
    return data.model_copy(
        update={
            "title": diagnosis.title,
            "cause": diagnosis.cause,
            "remediation": diagnosis.remediation,
        }
    )


def _parse_external_conversation_item(
    body: SessionEventInput,
) -> NewConversationItem:
    """
    Validate and unpack an external conversation-item event.

    :param body: ``POST /events`` body whose type is
        :data:`_EXTERNAL_CONVERSATION_ITEM_TYPE`.
    :returns: A parsed :class:`NewConversationItem` ready to append.
    :raises OmnigentError: If required fields are missing or
        malformed.
    """
    item_type = body.data.get("item_type")
    if not isinstance(item_type, str) or item_type not in ITEM_TYPE_TO_DATA_CLS:
        raise OmnigentError(
            "external_conversation_item requires known data.item_type",
            code=ErrorCode.INVALID_INPUT,
        )
    item_data = body.data.get("item_data")
    if not isinstance(item_data, dict):
        raise OmnigentError(
            "external_conversation_item requires object data.item_data",
            code=ErrorCode.INVALID_INPUT,
        )
    response_id = body.data.get("response_id")
    if response_id is None:
        response_id = generate_task_id()
    if not isinstance(response_id, str) or not response_id.strip():
        raise OmnigentError(
            "external_conversation_item data.response_id must be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(response_id.strip()) > _EXTERNAL_RESPONSE_ID_MAX_LEN:
        raise OmnigentError(
            "external_conversation_item data.response_id must be at most "
            f"{_EXTERNAL_RESPONSE_ID_MAX_LEN} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    message_id = body.data.get("message_id")
    if message_id is not None and (not isinstance(message_id, str) or not message_id):
        raise OmnigentError(
            "external_conversation_item data.message_id must be a non-empty string",
            code=ErrorCode.INVALID_INPUT,
        )
    # NOTE: producers that can re-post (the native transcript forwarders
    # retry timed-out POSTs whose disposition they cannot know) send a
    # ``data.source_id`` dedup key; the persist path derives the item's
    # stable id from it so the append is idempotent (see
    # ``_persist_external_conversation_item``). Items without one keep the
    # store-assigned random id and no server-side dedup.
    # Cap a native tool result so a multi-MB output isn't persisted + broadcast as one frame.
    if item_type == "function_call_output" and isinstance(item_data.get("output"), str):
        item_data = {**item_data, "output": cap_tool_output(item_data["output"])}
    if item_type == "terminal_command":
        # Only the pending-input drain can establish submission ownership.
        item_data = {key: value for key, value in item_data.items() if key != "submission"}
    try:
        data = parse_item_data(item_type, {"type": item_type, **item_data})
    except (ValueError, TypeError) as exc:
        raise OmnigentError(
            f"Invalid data payload for external item type {item_type!r}: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    if message_id is not None and isinstance(data, MessageData) and data.role == "assistant":
        data = data.model_copy(update={"stream_message_id": message_id})
    if isinstance(data, ErrorData):
        data = _diagnose_external_error(data)
    return NewConversationItem(
        type=item_type,
        response_id=response_id.strip(),
        data=data,
    )


@restart_on_stale_cursor
def _find_claude_native_subagent_child(
    conversation_store: ConversationStore,
    parent_id: str,
    subagent_id: str,
) -> Conversation | None:
    """
    Look up an existing claude-native sub-agent child by its Claude-
    side ``subagent_id``.

    Used to make :func:`_persist_external_subagent_start` idempotent:
    the forwarder retries on transient HTTP errors, so two POSTs may
    carry the same ``subagent_id`` for the same physical sub-agent —
    we want both to resolve to the same child Conversation row.

    :param conversation_store: Store to query.
    :param parent_id: Parent (claude-native) conversation id,
        e.g. ``"conv_parent987"``.
    :param subagent_id: Stable Claude-side identifier read from
        ``agent-<id>.meta.json``'s directory name, e.g.
        ``"a5c7effac5a9a35ab"``.
    :returns: The matching child :class:`Conversation`, or ``None``
        when no row has been minted for this sub-agent yet.
    """
    # Page through all children so the lookup isn't capped by result
    # ordering. A parent with > 100 sub-agents would otherwise miss the
    # existing row for an older ``subagent_id`` and fall through to
    # ``create_conversation``, which then trips the
    # ``(parent, title)`` unique constraint instead of returning the
    # existing child id.
    after: str | None = None
    while True:
        page = conversation_store.find_sub_agent_children_by_label_page(
            parent_id,
            {_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY: [subagent_id]},
            after=after,
            include_archived=True,
        )
        for child in page.data:
            if child.labels.get(_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY) == subagent_id:
                return child
        if not page.has_more or page.last_id is None:
            return None
        after = page.last_id


@restart_on_stale_cursor
def _find_acp_subagent_child(
    conversation_store: ConversationStore,
    parent_id: str,
    subagent_id: str,
) -> Conversation | None:
    """
    Look up an existing ACP sub-agent child by its harness-side id.

    Mirrors :func:`_find_claude_native_subagent_child` (including its
    pagination, so a parent with many sub-agents still finds an older row)
    but keys on :data:`_ACP_SUBAGENT_ID_LABEL_KEY`.

    :param conversation_store: Store to query.
    :param parent_id: Parent conversation id, e.g. ``"conv_parent987"``.
    :param subagent_id: The agent's own sub-agent id, e.g. ``"a0ac9364"``.
    :returns: The matching child :class:`Conversation`, or ``None``.
    """
    after: str | None = None
    while True:
        page = conversation_store.find_sub_agent_children_by_label_page(
            parent_id,
            {_ACP_SUBAGENT_ID_LABEL_KEY: [subagent_id]},
            after=after,
            include_archived=True,
        )
        for child in page.data:
            if child.labels.get(_ACP_SUBAGENT_ID_LABEL_KEY) == subagent_id:
                return child
        if not page.has_more or page.last_id is None:
            return None
        after = page.last_id


async def _persist_external_acp_subagent_start(
    parent_id: str,
    parent_conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Mint a child :class:`Conversation` for an ACP agent's sub-agent.

    The ACP counterpart of :func:`_persist_external_subagent_start`. An ACP
    agent (e.g. Devin) runs its sub-agents inside its own single session, so the
    child is a display row: it inherits the parent's ``agent_id`` and, crucially,
    carries **no** ``omnigent.wrapper`` value. That absence is load-bearing — a
    native subagent wrapper value makes the UI label the child with that vendor's
    name (a Devin sub-agent minted through the claude path renders as "Claude
    Code"), whereas with none the child's harness resolves through
    :func:`_resolve_harness_impl` to the parent's (e.g. ``devin``) and the UI
    labels it from the harness catalog.

    The shared ACP event does not identify a concrete harness, so creation
    telemetry leaves it unresolved for both new and adopted children.

    Idempotent: a redelivery with the same ``subagent_id`` returns the existing
    child id, with a title-collision recovery path matching the native helpers.

    :param parent_id: Parent conversation id, e.g. ``"conv_parent987"``.
    :param parent_conv: Pre-fetched parent row; its ``agent_id`` / ``runner_id``
        are copied onto the child.
    :param body: The POST event body. Required ``data`` keys: ``subagent_id``
        (the agent's own id) and ``title`` (the row label). Optional:
        ``description`` (the delegated task).
    :param conversation_store: Store used to read existing children and create
        the new row.
    :returns: The child conversation id, e.g. ``"conv_child456"``.
    :raises OmnigentError: 400 when a required key is missing or the parent has
        no ``agent_id``.
    """
    subagent_id = body.data.get("subagent_id")
    title_raw = body.data.get("title")
    description = body.data.get("description") or ""
    if not isinstance(subagent_id, str) or not subagent_id:
        raise OmnigentError(
            "external_acp_subagent_start requires non-empty data.subagent_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(title_raw, str) or not title_raw:
        raise OmnigentError(
            "external_acp_subagent_start requires non-empty data.title",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(description, str):
        raise OmnigentError(
            "external_acp_subagent_start data.description must be a string",
            code=ErrorCode.INVALID_INPUT,
        )
    if parent_conv.agent_id is None:
        raise OmnigentError(
            f"parent session {parent_id!r} has no agent_id; cannot create an ACP sub-agent child",
            code=ErrorCode.INVALID_INPUT,
        )

    existing = await asyncio.to_thread(
        _find_acp_subagent_child, conversation_store, parent_id, subagent_id
    )
    if existing is not None:
        return existing.id

    labels = {
        _ACP_SUBAGENT_ID_LABEL_KEY: subagent_id,
        _ACP_SUBAGENT_DESCRIPTION_LABEL_KEY: description,
    }
    # ``(parent_conversation_id, title)`` is unique, and an agent can give two
    # parallel sub-agents the same label, so the stable id disambiguates. The
    # rail hides the post-colon half, so the user still reads just the label.
    title = f"{title_raw}:{subagent_id}"
    try:
        child = await asyncio.to_thread(
            conversation_store.create_conversation,
            kind="sub_agent",
            title=title,
            parent_conversation_id=parent_id,
            agent_id=parent_conv.agent_id,
            runner_id=parent_conv.runner_id,
            sub_agent_name=title_raw,
        )
    except NameAlreadyExistsError:
        # The unique index fired but the label lookup missed — a concurrent POST
        # won the insert, or an earlier one died before ``set_labels``. Adopt the
        # row and re-stamp, mirroring the native helpers' recovery.
        adopted = await asyncio.to_thread(
            _find_subagent_child_by_title,
            conversation_store,
            parent_id,
            title,
            include_archived=True,
        )
        if adopted is None:
            raise
        await asyncio.to_thread(conversation_store.set_labels, adopted.id, labels)
        await _publish_session_created(
            parent_id, adopted.id, parent_conv.agent_id, conversation_store, harness=None
        )
        return adopted.id
    await asyncio.to_thread(conversation_store.set_labels, child.id, labels)
    await _publish_session_created(
        parent_id, child.id, parent_conv.agent_id, conversation_store, harness=None
    )
    return child.id


@restart_on_stale_cursor
def _find_subagent_child_by_title(
    conversation_store: ConversationStore,
    parent_id: str,
    title: str,
    *,
    include_archived: bool = False,
) -> Conversation | None:
    """
    Look up an existing sub-agent child by its exact title.

    Recovery path for duplicate-title races: when ``create_conversation``
    trips the ``(parent_conversation_id, title)`` unique index but the
    label-based idempotency lookup missed — the original POST crashed
    after creating the row and before ``set_labels`` ran — the row can
    only be found by the title itself. Native sub-agent titles embed the
    stable harness-side id (e.g. ``"Explore:a5c7effac5a9a35ab"``,
    ``"codex-native-ui-subagent:<thread_id>"``), so an exact title match
    under the same parent identifies the same physical sub-agent.

    :param conversation_store: Store to query.
    :param parent_id: Parent conversation id, e.g. ``"conv_parent987"``.
    :param title: Exact child title, e.g. ``"Explore:a5c7effac5a9a35ab"``.
    :param include_archived: Also match archived children. Collision recovery
        passes ``True``: an archived child still holds its title in the unique check.
    :returns: Matching child :class:`Conversation`, or ``None`` when no
        row under *parent_id* carries that title.
    """
    after: str | None = None
    while True:
        page = conversation_store.list_conversations(
            kind="sub_agent",
            parent_conversation_id=parent_id,
            title=title,
            limit=100,
            after=after,
            include_archived=include_archived,
        )
        for child in page.data:
            if child.title == title:
                return child
        if not page.has_more or page.last_id is None:
            return None
        after = page.last_id


async def _publish_session_created(
    parent_id: str,
    child_session_id: str,
    agent_id: str | None,
    conversation_store: ConversationStore,
    *,
    harness: str | None,
) -> None:
    """
    Emit ``session.created`` on the parent's stream for a child session.

    Clients watching the parent (e.g. the web Subagents rail tab)
    invalidate their ``child_sessions`` cache and re-fetch on this
    event.

    :param parent_id: Parent conversation id, e.g. ``"conv_parent987"``.
    :param child_session_id: The minted (or adopted) child id, e.g.
        ``"conv_child456"``.
    :param agent_id: Agent id stamped on the child (the parent's
        agent), e.g. ``"ag_abc123"``. ``None`` only for legacy parents
        without one.
    :param conversation_store: Store for the durable parent-chat activity link.
    :param harness: The harness identified by the child event, or ``None`` when unknown.
    """
    event = SessionCreatedEvent(
        type="session.created",
        conversation_id=parent_id,
        child_session_id=child_session_id,
        agent_id=agent_id,
        parent_session_id=parent_id,
    )
    session_stream.publish(parent_id, event.model_dump())
    # Native-harness sub-agents are minted outside the general create path's
    # ``session_created`` logger, so emit the join key here. Log the child
    # explicitly without rebinding the parent relay's request scope.
    # ``creation_kind="child"`` matches the general path's classification (these
    # always have a parent) so both signals agree across every creation path.
    _logger.info(
        "Sub-agent session created",
        extra=debug_event(
            "session_created",
            session_id=child_session_id,
            agent_id=agent_id,
            session_kind="sub_agent",
            parent_session_id=parent_id,
            creation_kind="child",
            **harness_attributes(harness, source="subagent_event"),
        ),
    )
    from omnigent.server.subagent_activity import record_subagent_activity

    await record_subagent_activity(
        child_session_id, "delegated", conversation_store, parent_id=parent_id
    )


async def _persist_external_subagent_start(
    parent_id: str,
    parent_conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Mint a child :class:`Conversation` row for a claude-native
    sub-agent and emit the parent's ``session.created`` SSE event.

    Claude Code spawns sub-agents internally via tools or forked skills and
    never POSTs to Omnigent to register them. The forwarder watches the
    parent's on-disk ``subagents/`` directory and calls this handler
    when a new ``.meta.json`` appears. We reuse the parent's
    ``agent_id`` (claude-native sub-agents don't have their own
    omnigent agent), stamp identifying labels, and publish the
    same ``session.created`` event omnigent-spawned children fire
    so the rail's ``child_sessions`` cache invalidates.

    Idempotent: a second POST with the same ``subagent_id`` returns
    the existing child's id without creating a duplicate — via the
    label lookup when the row is fully stamped, or via title-collision
    recovery when an earlier POST died between ``create_conversation``
    and ``set_labels`` (the recovery also re-stamps the labels so the
    row is healed for subsequent deliveries).

    :param parent_id: Parent (claude-native) conversation id,
        e.g. ``"conv_parent987"``.
    :param parent_conv: Pre-fetched parent row — its ``agent_id`` is
        copied onto the child and its labels disambiguate
        claude-native parents from other harnesses.
    :param body: The POST event body. Required ``data`` keys:
        ``subagent_id`` (Claude-side id, e.g. ``"a5c7eff..."``),
        ``agent_type`` (e.g. ``"Explore"``), ``description``
        (free-form display label). Optional ``tool_use_id`` links a
        tool-spawned child to its call; forked skills have no tool call.
    :param conversation_store: Store used to read existing children
        (for idempotency) and create the new row.
    :returns: The child conversation id, e.g. ``"conv_child456"``.
    :raises OmnigentError: 400 if the payload is missing any of
        the required keys; 400 if the parent has no ``agent_id``
        (claude-native parents always carry one, so this would be
        a corrupted row).
    """
    subagent_id = body.data.get("subagent_id")
    agent_type = body.data.get("agent_type")
    description = body.data.get("description")
    tool_use_id = body.data.get("tool_use_id")
    if not isinstance(subagent_id, str) or not subagent_id:
        raise OmnigentError(
            "external_subagent_start requires non-empty data.subagent_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(agent_type, str) or not agent_type:
        raise OmnigentError(
            "external_subagent_start requires non-empty data.agent_type",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(description, str):
        raise OmnigentError(
            "external_subagent_start requires data.description (string)",
            code=ErrorCode.INVALID_INPUT,
        )
    if "tool_use_id" in body.data and (not isinstance(tool_use_id, str) or not tool_use_id):
        raise OmnigentError(
            "external_subagent_start requires non-empty data.tool_use_id when provided",
            code=ErrorCode.INVALID_INPUT,
        )
    if parent_conv.agent_id is None:
        # claude-native parents are always created with an agent_id
        # by ``omnigent claude`` (the synthetic Claude bundle).
        # A null agent_id here means we're being called against a
        # legacy / corrupt row — fail loud rather than silently
        # mint a child without a parent agent.
        raise OmnigentError(
            f"parent session {parent_id!r} has no agent_id; cannot "
            "create a claude-native sub-agent child",
            code=ErrorCode.INVALID_INPUT,
        )

    # Idempotency: a forwarder retry with the same subagent_id must
    # resolve to the same child row, not mint a duplicate. The
    # forwarder also persists its own cursor file so this should be
    # rare, but the network is unreliable and the cursor write
    # happens after the POST.
    existing = await asyncio.to_thread(
        _find_claude_native_subagent_child,
        conversation_store,
        parent_id,
        subagent_id,
    )
    if existing is not None:
        from omnigent.server.subagent_activity import record_subagent_activity

        await record_subagent_activity(
            existing.id, "delegated", conversation_store, parent_id=parent_id
        )
        return existing.id

    # Title format mirrors omnigent-spawned children
    # (``"{tool}:{session_name}"``). The ``session_name`` half must be
    # unique per parent because the conversation store has a
    # ``(parent_conversation_id, title)`` unique index — using the
    # description here would collide whenever Claude's LLM passes the
    # same agentType + description for parallel sub-agents (which the
    # Task tool does routinely). The ``subagent_id`` is the only stable
    # per-sub-agent identifier in the meta file, so it goes here.
    #
    # The title is therefore a uniqueness key, not a display string:
    # nothing user-facing should render it. The human-readable
    # description goes on a label below, and
    # ``_claude_subagent_display_tool`` turns that label into the
    # rail's row label.
    title = f"{agent_type}:{subagent_id}"
    labels = {
        _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
        _CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY: subagent_id,
        _CLAUDE_NATIVE_DESCRIPTION_LABEL_KEY: description,
    }
    if tool_use_id is not None:
        labels[_CLAUDE_NATIVE_TOOL_USE_ID_LABEL_KEY] = tool_use_id

    try:
        child = await asyncio.to_thread(
            conversation_store.create_conversation,
            kind="sub_agent",
            title=title,
            parent_conversation_id=parent_id,
            agent_id=parent_conv.agent_id,
            runner_id=parent_conv.runner_id,
            sub_agent_name=agent_type,
        )
    except NameAlreadyExistsError as exc:
        # The (parent, title) unique index fired: the row already exists
        # but the label-based idempotency lookup above missed it — either
        # a concurrent POST won the insert race, or an earlier POST died
        # after create_conversation and before set_labels, leaving an
        # unlabeled row. Without this recovery every forwarder redelivery
        # 500s on the same collision until the forwarder gives up and
        # parks the sub-agent (it then never appears in the rail). Adopt
        # the existing row and re-stamp its labels (idempotent upsert) so
        # the next delivery takes the fast label-lookup path.
        adopted = await asyncio.to_thread(
            _find_subagent_child_by_title,
            conversation_store,
            parent_id,
            title,
            include_archived=True,
        )
        if adopted is None:
            # The colliding row went away before the lookup; a retry creates or finds it.
            raise OmnigentError(
                f"sub-agent {subagent_id!r} is being registered concurrently; retry",
                code=ErrorCode.CONFLICT,
            ) from exc
        await asyncio.to_thread(conversation_store.set_labels, adopted.id, labels)
        # The POST that created this orphan died before reaching the
        # ``session.created`` publish below, so live clients (the web
        # Subagents rail) have never heard about the child — emit it now.
        # In the concurrent-race case the winner also published; a
        # duplicate event is a harmless extra cache invalidation.
        await _publish_session_created(
            parent_id,
            adopted.id,
            parent_conv.agent_id,
            conversation_store,
            harness=CLAUDE_NATIVE_CODING_AGENT.harness,
        )
        return adopted.id
    await asyncio.to_thread(conversation_store.set_labels, child.id, labels)
    await _publish_session_created(
        parent_id,
        child.id,
        parent_conv.agent_id,
        conversation_store,
        harness=CLAUDE_NATIVE_CODING_AGENT.harness,
    )
    return child.id


def _antigravity_subagent_title(role: str, cascade_id: str) -> str:
    """
    Build the child row title for an agy sub-agent.

    ``"<role>:<cascade id>"``. The Agents rail splits a child title on its FIRST
    colon into ``tool`` / ``session_name``, so this renders the role as the agent
    name and the cascade id as the correlation handle with no rail-side special
    case — unlike claude/codex children, which need a display helper each. Any
    colon inside the role is folded to a dash so that split lands where intended.

    The cascade id is agy's own stable per-sub-agent id, which also makes the
    title the idempotency key: a redelivered start trips the
    ``(parent_conversation_id, title)`` unique index instead of minting a second
    row for the same sub-agent.

    :param role: agy ``subagentSpec`` role, e.g. ``"App Router Code Reviewer"``.
    :param cascade_id: agy child conversation id, e.g. ``"1eca7625-…"``.
    :returns: Child conversation title.
    """
    head = role.replace(":", "-").strip() or _ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK
    return f"{head}:{cascade_id}"


def _antigravity_subagent_labels_from_body(
    cascade_id: str,
    body: SessionEventInput,
) -> dict[str, str]:
    """
    Build the label dict for an agy sub-agent child row.

    :param cascade_id: agy child conversation id, e.g. ``"1eca7625-…"``.
    :param body: Validated ``external_antigravity_subagent_start`` event body.
    :returns: Labels to upsert on the child conversation row.
    """
    labels: dict[str, str] = {
        _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
        _ANTIGRAVITY_NATIVE_SUBAGENT_CASCADE_ID_LABEL_KEY: cascade_id,
    }
    for data_key, label_key in (
        ("tool_call_id", _ANTIGRAVITY_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY),
        ("role", _ANTIGRAVITY_NATIVE_SUBAGENT_ROLE_LABEL_KEY),
        ("agent_type", _ANTIGRAVITY_NATIVE_SUBAGENT_TYPE_LABEL_KEY),
    ):
        value = body.data.get(data_key)
        if isinstance(value, str) and value:
            labels[label_key] = value
    return labels


async def _create_and_publish_antigravity_child(
    parent_id: str,
    parent_conv: Conversation,
    title: str,
    agent_type: str,
    labels: dict[str, str],
    conversation_store: ConversationStore,
) -> str:
    """
    Create an agy sub-agent child row and publish ``session.created``.

    :param parent_id: Parent antigravity-native conversation id.
    :param parent_conv: Parent row whose ``agent_id`` / ``runner_id`` the child
        inherits.
    :param title: Child title from :func:`_antigravity_subagent_title`.
    :param agent_type: agy ``subagentSpec`` type, e.g. ``"research"``.
    :param labels: Labels to stamp on the new child row.
    :param conversation_store: Store used to create the child row.
    :returns: New child conversation id, e.g. ``"conv_child456"``.
    """
    try:
        child = await asyncio.to_thread(
            conversation_store.create_conversation,
            kind="sub_agent",
            title=title,
            parent_conversation_id=parent_id,
            agent_id=parent_conv.agent_id,
            runner_id=parent_conv.runner_id,
            sub_agent_name=agent_type or _ANTIGRAVITY_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
        )
    except NameAlreadyExistsError:
        # The (parent, title) unique index fired: a concurrent start, or a
        # redelivery that arrived before ``set_labels`` ran. Adopt the row and
        # upsert labels rather than 500ing the sub-agent out of the rail.
        existing = await asyncio.to_thread(
            _find_subagent_child_by_title,
            conversation_store,
            parent_id,
            title,
            include_archived=True,
        )
        if existing is None:
            raise
        await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
        # An orphaned row's creator died before publishing, so live clients have
        # never heard about this child; a duplicate publish in the race case is a
        # harmless extra cache invalidation.
        await _publish_session_created(
            parent_id,
            existing.id,
            parent_conv.agent_id,
            conversation_store,
            harness=ANTIGRAVITY_NATIVE_CODING_AGENT.harness,
        )
        return existing.id
    await asyncio.to_thread(conversation_store.set_labels, child.id, labels)
    await _publish_session_created(
        parent_id,
        child.id,
        parent_conv.agent_id,
        conversation_store,
        harness=ANTIGRAVITY_NATIVE_CODING_AGENT.harness,
    )
    return child.id


@restart_on_stale_cursor
def _find_codex_native_subagent_child(
    conversation_store: ConversationStore,
    parent_id: str,
    thread_id: str,
) -> Conversation | None:
    """
    Look up an existing Codex-native sub-agent child by its Codex thread id.

    Makes ``_persist_external_codex_subagent_start`` idempotent: when the
    forwarder re-posts because it observed both ``item/started`` and
    ``item/completed`` for the same collab item, the second POST returns
    the existing child row rather than creating a duplicate.

    :param conversation_store: Store to query.
    :param parent_id: Parent codex-native conversation id, e.g.
        ``"conv_parent987"``.
    :param thread_id: Codex child thread id, e.g.
        ``"019e8720-98d7-7b23-ac0a-bfb0eb02e0c9"``.
    :returns: Matching child :class:`Conversation`, or ``None`` when no
        row exists for this thread id.
    """
    after: str | None = None
    while True:
        page = conversation_store.find_sub_agent_children_by_label_page(
            parent_id,
            {_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: [thread_id]},
            after=after,
            include_archived=True,
        )
        for child in page.data:
            if child.labels.get(_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY) == thread_id:
                return child
        if not page.has_more or page.last_id is None:
            return None
        after = page.last_id


def _codex_subagent_display_tool(labels: dict[str, str]) -> str:
    """
    Return the UI-facing label for a Codex child session.

    Uses the Codex-assigned nickname when available, then the agent
    role, then ``"Codex"`` as a generic fallback.

    :param labels: Conversation labels from a Codex child row.
    :returns: Display label, e.g. ``"auth-auditor"``.
    """
    nickname = labels.get(_CODEX_NATIVE_SUBAGENT_NICKNAME_LABEL_KEY)
    if nickname:
        return nickname
    role = labels.get(_CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY)
    if role:
        return role
    return _CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK


def _claude_subagent_display_tool(conv: Conversation, labels: dict[str, str]) -> str | None:
    """
    Return the UI-facing label for a Claude Code sub-agent child.

    The Task tool's free-form ``description`` ("wave-worker-696") is
    the only part a human recognises, so it wins. Without one, fall
    back to the agent type's trailing segment: plugin-namespaced types
    arrive as ``"rpw-published:debug-lead"`` and only the agent name
    carries meaning. The row's title is a uniqueness key built from the
    opaque ``subagent_id``, so it is never a display candidate.

    :param conv: Claude-native sub-agent child row; its
        ``sub_agent_name`` holds the Claude ``agentType``.
    :param labels: Conversation labels from that row.
    :returns: Display label, e.g. ``"wave-worker-696"`` or
        ``"debug-lead"``; ``None`` when the row carries neither.
    """
    description = " ".join((labels.get(_CLAUDE_NATIVE_DESCRIPTION_LABEL_KEY) or "").split())
    if description:
        return description
    agent_type = (conv.sub_agent_name or "").strip()
    if agent_type:
        return agent_type.rpartition(":")[2] or agent_type
    return None


def _is_claude_native_subagent(conv: Conversation) -> bool:
    """
    Return whether a child conversation tracks a Claude Code sub-agent.

    :param conv: Conversation row to inspect.
    :returns: ``True`` when the row carries the claude-native sub-agent
        wrapper label.
    """
    return (
        conv.kind == "sub_agent"
        and conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
        == _CLAUDE_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE
    )


def _is_codex_native_subagent(conv: Conversation) -> bool:
    """
    Return whether a child conversation tracks a Codex internal sub-agent.

    :param conv: Conversation row to inspect.
    :returns: ``True`` when the row carries the codex-native sub-agent
        wrapper label.
    """
    return (
        conv.kind == "sub_agent"
        and conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
        == _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE
    )


def _background_task_delivery_status(
    status: str,
    background_task_count: int | None,
    conv: Conversation,
) -> str:
    """Collapse a background-task ``waiting`` back to ``idle``.

    A claude-native session relabels its ``Stop`` turn-end ``idle`` to
    ``waiting`` (in the forwarder) while background shells linger. The turn
    itself is over — the TUI takes a new prompt immediately — so ``waiting``
    misreports the session as mid-turn everywhere the status is read as a
    turn gate: the composer queues each send behind "Steer", the sidebar dot
    spins, and because ``waiting`` keeps ``_session_active_response_cache``
    populated a reconnect reopens the settled turn's streaming bubble. For a
    sub-agent it also hangs the orchestrator — the terminal-delivery branch
    in ``post_event`` keys off ``idle``/``failed`` and no follow-up ``Stop``
    ever comes.

    The tally alone already drives every background-shell affordance at
    ``idle`` (the in-chat "N background tasks still running" indicator reads
    the count, not the status), so deliver ``idle`` and let the count speak
    for the shells. Normalizing here rather than in the forwarder also covers
    runners that predate the change.

    Codex-internal children keep ``waiting``: they never emit a claude-native
    ``Stop`` hook, and their status is consumed inside the app-server thread
    tree rather than through this delivery branch.

    :param status: The incoming external status, e.g. ``"waiting"``.
    :param background_task_count: Parsed background-shell tally, or ``None``.
    :param conv: The conversation the status is for.
    :returns: ``"idle"`` for a background-task ``waiting`` on any non-codex
        session; otherwise ``status`` unchanged.
    """
    if (
        status == "waiting"
        and background_task_count is not None
        and background_task_count > 0
        and not _is_codex_native_subagent(conv)
    ):
        return "idle"
    return status


# Cap the per-shell detail a single edge can carry, mirroring the forwarder's
# own cap so a malformed payload can't bloat the status event server-side.
_MAX_FORWARDED_BACKGROUND_TASKS = 100


def _parse_background_tasks(raw: object) -> list[BackgroundTaskInfo] | None:
    """
    Validate the ``background_tasks`` detail off an external status edge.

    The claude-native forwarder sends this alongside a positive
    ``background_task_count`` (see :func:`_background_task_delivery_status`).
    It is best-effort display data: non-dict / unvalidatable entries are
    dropped rather than failing the whole edge, and the list is capped at
    :data:`_MAX_FORWARDED_BACKGROUND_TASKS`.

    :param raw: The raw ``data.background_tasks`` value off the wire.
    :returns: Parsed detail, or ``None`` when absent or nothing validated.
    """
    if not isinstance(raw, list):
        return None
    parsed: list[BackgroundTaskInfo] = []
    for entry in raw[:_MAX_FORWARDED_BACKGROUND_TASKS]:
        if not isinstance(entry, dict):
            continue
        try:
            parsed.append(BackgroundTaskInfo.model_validate(entry))
        except ValidationError:
            continue
    return parsed or None


def _codex_subagent_labels_from_body(
    thread_id: str,
    body: SessionEventInput,
) -> dict[str, str]:
    """
    Build the label dict for a Codex-native sub-agent child row.

    :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param body: Validated ``external_codex_subagent_start`` event body.
    :returns: Labels to upsert on the child conversation row.
    """
    labels: dict[str, str] = {
        _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: thread_id,
    }
    for data_key, label_key in (
        ("parent_thread_id", _CODEX_NATIVE_SUBAGENT_PARENT_THREAD_ID_LABEL_KEY),
        ("tool_call_id", _CODEX_NATIVE_SUBAGENT_TOOL_CALL_ID_LABEL_KEY),
        ("prompt", _CODEX_NATIVE_SUBAGENT_PROMPT_LABEL_KEY),
        ("agent_nickname", _CODEX_NATIVE_SUBAGENT_NICKNAME_LABEL_KEY),
        ("agent_role", _CODEX_NATIVE_SUBAGENT_ROLE_LABEL_KEY),
    ):
        value = body.data.get(data_key)
        if isinstance(value, str) and value:
            labels[label_key] = value
    parent_item_id = body.data.get("parent_item_id")
    if isinstance(parent_item_id, str):
        from omnigent.harnesses.codex_native.side_chat import PARENT_REFERENCE_ITEM_LABEL

        labels[PARENT_REFERENCE_ITEM_LABEL] = parent_item_id
    return labels


async def _create_and_publish_codex_child(
    parent_id: str,
    parent_conv: Conversation,
    thread_id: str,
    labels: dict[str, str],
    conversation_store: ConversationStore,
) -> str:
    """
    Create a new Codex child Conversation row and publish ``session.created``.

    :param parent_id: Parent codex-native conversation id, e.g.
        ``"conv_parent987"``.
    :param parent_conv: Parent row whose ``agent_id`` and ``runner_id``
        are inherited by the child.
    :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param labels: Labels to stamp on the new child row.
    :param conversation_store: Store used to create the child row.
    :returns: New child conversation id, e.g. ``"conv_child456"``.
    """
    # Stable title so the (parent, title) unique index prevents race-condition
    # duplicate rows when the forwarder retries a failed registration.
    title = f"codex-native-ui-subagent:{thread_id}"
    side_chat = is_side_chat_child(labels)
    try:
        child = await asyncio.to_thread(
            conversation_store.create_conversation,
            kind="sub_agent",
            title=title,
            parent_conversation_id=parent_id,
            agent_id=parent_conv.agent_id,
            runner_id=parent_conv.runner_id,
            sub_agent_name=_CODEX_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
            model_override=(
                (concrete_reported_model(parent_conv.reported_model) or parent_conv.model_override)
                if side_chat
                else None
            ),
            reasoning_effort=parent_conv.reasoning_effort if side_chat else None,
            # Lists the /side fork in its parent's Workspace rail on every device.
            side_chat_parent_id=parent_conv.id if side_chat else None,
        )
    except NameAlreadyExistsError:
        # A concurrent POST (or a retry that arrived before set_labels ran)
        # already created the row — find it and upsert labels instead.
        existing = await asyncio.to_thread(
            _find_codex_native_subagent_child, conversation_store, parent_id, thread_id
        )
        if existing is None:
            # The thread-id label never landed (the original POST died
            # between create_conversation and set_labels), so the label
            # lookup can't see the row. The title embeds the same thread
            # id and must exist for the unique index to have fired — fall
            # back to it so redelivery heals the unlabeled row instead of
            # permanently 500ing.
            existing = await asyncio.to_thread(
                _find_subagent_child_by_title,
                conversation_store,
                parent_id,
                title,
                include_archived=True,
            )
        if existing is not None:
            await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
            # An orphaned row's creator died before publishing
            # ``session.created``, so live clients have never heard about
            # this child — emit it now. In the concurrent-race case the
            # winner also published; the duplicate is a harmless extra
            # cache invalidation.
            await _publish_session_created(
                parent_id,
                existing.id,
                parent_conv.agent_id,
                conversation_store,
                harness=CODEX_NATIVE_CODING_AGENT.harness,
            )
            return existing.id
        raise
    await asyncio.to_thread(conversation_store.set_labels, child.id, labels)
    await _publish_session_created(
        parent_id,
        child.id,
        parent_conv.agent_id,
        conversation_store,
        harness=CODEX_NATIVE_CODING_AGENT.harness,
    )
    return child.id


def _find_devin_native_subagent_child(
    conversation_store: ConversationStore,
    parent_id: str,
    agent_id: str,
) -> Conversation | None:
    """Look up an existing devin-native sub-agent child by Devin's ``agent_id``.

    Makes :func:`_persist_external_devin_subagent_start` idempotent: the forwarder
    re-posts a sub-agent whenever it reconstructs the (already finished, stable)
    transcript, so a redelivery must resolve to the same child row.

    :param conversation_store: Store to query.
    :param parent_id: Parent devin-native conversation id, e.g. ``"conv_parent987"``.
    :param agent_id: Devin sub-agent id, e.g. ``"690d786b"``.
    :returns: Matching child :class:`Conversation`, or ``None``.
    """
    after: str | None = None
    while True:
        page = conversation_store.find_sub_agent_children_by_label_page(
            parent_id,
            {_DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY: [agent_id]},
            after=after,
            include_archived=True,
        )
        for child in page.data:
            if child.labels.get(_DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY) == agent_id:
                return child
        if not page.has_more or page.last_id is None:
            return None
        after = page.last_id


def _devin_subagent_labels_from_body(agent_id: str, body: SessionEventInput) -> dict[str, str]:
    """Build the label dict for a devin-native sub-agent child row.

    :param agent_id: Devin sub-agent id (idempotency key + display source).
    :param body: Validated ``external_devin_subagent_start`` event body.
    :returns: Labels to upsert on the child conversation row.
    """
    labels: dict[str, str] = {
        _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
        _DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY: agent_id,
    }
    for data_key, label_key in (
        ("title", _DEVIN_NATIVE_SUBAGENT_TITLE_LABEL_KEY),
        ("tool_use_id", _DEVIN_NATIVE_SUBAGENT_TOOL_USE_ID_LABEL_KEY),
    ):
        value = body.data.get(data_key)
        if isinstance(value, str) and value:
            labels[label_key] = value
    return labels


async def _create_and_publish_devin_child(
    parent_id: str,
    parent_conv: Conversation,
    agent_id: str,
    labels: dict[str, str],
    conversation_store: ConversationStore,
) -> str:
    """Create a new devin-native sub-agent child row and publish ``session.created``.

    :param parent_id: Parent devin-native conversation id.
    :param parent_conv: Parent row whose ``agent_id`` + ``runner_id`` the child inherits.
    :param agent_id: Devin sub-agent id, the title's unique half.
    :param labels: Labels to stamp on the new child row.
    :param conversation_store: Store used to create the child row.
    :returns: New child conversation id.
    """
    # Stable title so the (parent, title) unique index prevents duplicate rows
    # when the forwarder retries a registration.
    title = f"{_DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE}:{agent_id}"
    try:
        child = await asyncio.to_thread(
            conversation_store.create_conversation,
            kind="sub_agent",
            title=title,
            parent_conversation_id=parent_id,
            agent_id=parent_conv.agent_id,
            runner_id=parent_conv.runner_id,
            sub_agent_name=_DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK,
        )
    except NameAlreadyExistsError:
        existing = await asyncio.to_thread(
            _find_devin_native_subagent_child, conversation_store, parent_id, agent_id
        )
        if existing is None:
            existing = await asyncio.to_thread(
                _find_subagent_child_by_title,
                conversation_store,
                parent_id,
                title,
                include_archived=True,
            )
        if existing is not None:
            await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
            await _publish_session_created(
                parent_id,
                existing.id,
                parent_conv.agent_id,
                conversation_store,
                harness=DEVIN_NATIVE_CODING_AGENT.harness,
            )
            return existing.id
        raise
    await asyncio.to_thread(conversation_store.set_labels, child.id, labels)
    await _publish_session_created(
        parent_id,
        child.id,
        parent_conv.agent_id,
        conversation_store,
        harness=DEVIN_NATIVE_CODING_AGENT.harness,
    )
    return child.id


def _is_devin_native_subagent(conv: Conversation) -> bool:
    """Return whether a child conversation tracks a Devin sub-agent.

    :param conv: Conversation row to inspect.
    :returns: ``True`` when the row carries the devin-native sub-agent wrapper label.
    """
    return (
        conv.kind == "sub_agent"
        and conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
        == _DEVIN_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE
    )


def _devin_subagent_display_tool(labels: dict[str, str]) -> str:
    """Return the UI-facing label for a Devin sub-agent child.

    Uses the ``run_subagent`` title Devin assigned (e.g. "Write alpha.txt"), else
    a generic ``"Devin"`` fallback.

    :param labels: Conversation labels from a Devin child row.
    :returns: Display label.
    """
    title = labels.get(_DEVIN_NATIVE_SUBAGENT_TITLE_LABEL_KEY)
    return title or _DEVIN_NATIVE_SUBAGENT_DISPLAY_FALLBACK


def _is_kiro_native_session(conv: Conversation) -> bool:
    """Return whether a conversation is backed by the native Kiro terminal."""
    return conv.labels.get("omnigent.wrapper") == "kiro-native-ui"


# Claude Code writes this record into its own transcript when a turn is
# interrupted (Escape, or steering while a tool is in flight). Anchored so a
# user's bracketed question such as "[Request interrupted by user?]" stays a
# real message. Kept in sync with `INTERRUPT_RE` in web/src/lib/systemMessage.ts,
# which re-classifies the mirrored record as a muted "Interrupted" marker.
_CLAUDE_INTERRUPT_RECORD_RE = re.compile(r"^\[Request interrupted by user(?: for tool use)?\]$")


def _is_native_interrupt_record(data: MessageData) -> bool:
    """
    Whether a mirrored user item is the vendor CLI's own interrupt record.

    The transcript forwarder mirrors every user-role record back, but this
    one is synthesized by Claude itself — it is not the round-trip of a web
    message, so no :mod:`omnigent.runtime.pending_inputs` entry exists for
    it. Draining one anyway shifts the FIFO by a slot: the marker absorbs
    the queued message's uploads and the real message persists with none.

    Runtime ``[System: ...]`` notices are deliberately NOT matched here.
    Those are posted through ``POST /v1/sessions/{id}/events`` and record a
    pending entry of their own (see
    :func:`_dispatch_session_event_to_runner`), so their mirror-back must
    keep draining normally.

    Matched on the first line only, exactly as ``parseSystemMessage`` does
    web-side. The two predicates must agree: a record the web hides as a
    marker but the server drains for would put the bug straight back.

    :param data: The mirrored user message's data, whose ``content`` is a
        list of block dicts, e.g. ``[{"type": "input_text", "text":
        "[Request interrupted by user]"}]``.
    :returns: ``True`` for an interrupt record, ``False`` for a real
        user message.
    """
    if any(
        isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
        for block in data.content
    ):
        return False
    text = _message_text(data.content)
    if text is None:
        return False
    first_line = text.strip().split("\n", 1)[0]
    return _CLAUDE_INTERRUPT_RECORD_RE.match(first_line) is not None


def _merge_pending_file_blocks(
    item: NewConversationItem,
    pending_content: list[dict[str, Any]],
) -> NewConversationItem:
    """
    Prepend a pending entry's file blocks onto a user-message item.

    The claude-native transcript mirrors a user message back as
    text-only — ``input_image`` / ``input_file`` blocks are dropped. The
    optimistic pending-input entry still carries them (with real
    ``file_id``s, assigned at upload), so we fold them into the durable
    item here. Without it the image renders only on the optimistic
    bubble and vanishes from history on the next reload.

    No-op when the pending entry has no file blocks, or when the item
    already carries file blocks (defensive — a future transcript that
    does include them must not be doubled).

    :param item: The parsed user-message item about to be persisted.
        Its ``data`` is a :class:`MessageData` whose ``content`` is a
        list of block dicts, e.g. ``[{"type": "input_text",
        "text": "hi"}]``.
    :param pending_content: The drained pending entry's content blocks,
        e.g. ``[{"type": "input_image", "file_id": "file_x",
        "filename": "a.png"}, {"type": "input_text", "text": "hi"}]``.
    :returns: A copy of *item* with the file blocks prepended, or *item*
        unchanged when there is nothing to merge.
    """
    if not isinstance(item.data, MessageData):
        return item
    file_blocks = [
        block
        for block in pending_content
        if isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
    ]
    if not file_blocks:
        return item
    already_has_files = any(
        isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
        for block in item.data.content
    )
    if already_has_files:
        return item
    merged_data = item.data.model_copy(update={"content": [*file_blocks, *item.data.content]})
    return item.model_copy(update={"data": merged_data})


def _message_text(content: list[dict[str, Any]]) -> str | None:
    """
    Extract joined text from message content blocks.

    :param content: Message content blocks, e.g.
        ``[{"type": "output_text", "text": "Done"}]``.
    :returns: Joined text from ``text`` / ``input_text`` fields,
        or ``None`` when no text field exists.
    """
    parts: list[str] = []
    found_text = False
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if not isinstance(text, str):
            text = block.get("input_text")
        if isinstance(text, str):
            found_text = True
            parts.append(text)
    return "\n".join(parts) if found_text else None


def _response_agent_name_from_store(
    conversation_store: ConversationStore,
    session_id: str,
    response_id: str | None,
) -> str | None:
    """Resolve a native failure's speaker without consulting the current binding."""
    if not response_id:
        return None
    page = conversation_store.list_items(
        session_id, limit=_EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT, order="desc", type="message"
    )
    names = {
        item.data.agent.strip()
        for item in page.data
        if item.response_id == response_id
        and isinstance(item.data, MessageData)
        and item.data.role == "assistant"
        and not item.data.is_meta
        and item.data.agent
        and item.data.agent.strip()
    }
    return next(iter(names)) if len(names) == 1 else None


def _latest_assistant_text_from_store(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    response_id: str | None = None,
    stop_at_user_message: bool = False,
) -> str | None:
    """
    Return the latest persisted assistant message text for a session.

    Native harnesses mirror completed transcript items to the AP
    server, not necessarily to the runner's in-memory history. This
    helper lets Omnigent forward the durable assistant output with the
    terminal-observed idle edge.

    :param conversation_store: Store used to read conversation items.
    :param session_id: Session/conversation id, e.g.
        ``"conv_child123"``.
    :param response_id: When known, only return text belonging to this turn.
    :param stop_at_user_message: Without a response id, stop at the latest
        non-meta user message so a failure cannot borrow an earlier reply.
    :returns: Latest assistant text, or ``None`` when none is
        persisted yet.
    """
    page = conversation_store.list_items(
        session_id,
        limit=_EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT,
        order="desc",
        type="message",
    )
    for item in page.data:
        if not isinstance(item.data, MessageData):
            continue
        if item.data.is_meta:
            continue
        if response_id is not None and item.response_id != response_id:
            continue
        if stop_at_user_message and response_id is None and item.data.role == "user":
            return None
        if item.data.role != "assistant":
            continue
        text = _message_text(item.data.content)
        if text is not None:
            return text
    return None


@dataclass(frozen=True)
class _RunnerForwardResult:
    """
    HTTP result from forwarding a session-control event to the runner.

    :param status_code: Runner response status, e.g. ``204``.
    :param body: Runner response body text. Empty string when the runner
        returns no body.
    """

    status_code: int
    body: str


def _require_external_status_forward(
    session_id: str,
    status: str,
    runner_result: _RunnerForwardResult | None,
) -> None:
    """
    Fail loudly when required external status forwarding does not land.

    Terminal native sub-agent completion is delivered to the parent
    runner through this forward. Dropping it would leave the parent
    waiting forever with no inbox result.

    :param session_id: Sub-agent session id, e.g. ``"conv_child123"``.
    :param status: External status value, e.g. ``"idle"``.
    :param runner_result: HTTP result returned by the runner, or ``None``
        when no runner could be reached.
    :returns: None.
    :raises OmnigentError: If the runner was unavailable or
        rejected the forwarded status.
    """
    if runner_result is None:
        raise OmnigentError(
            f"Could not reach runner to deliver external_session_status "
            f"{status!r} for sub-agent session {session_id!r}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if runner_result.status_code >= 400:
        detail = runner_result.body[:500]
        suffix = f": {detail}" if detail else ""
        raise OmnigentError(
            f"Runner rejected external_session_status {status!r} for "
            f"sub-agent session {session_id!r} with status "
            f"{runner_result.status_code}{suffix}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )


def _require_collaboration_mode_forward(
    session_id: str,
    enabled: bool,
    runner_result: _RunnerForwardResult | None,
) -> None:
    """
    Fail when a live Codex Plan-mode switch was not applied by the runner.

    Codex Plan mode is a loaded-thread collaboration mode inside Codex
    app-server. Persisting the Omnigent label without a successful runner
    update would make the web UI claim Plan mode while Codex still runs in
    the previous mode, so explicit UI toggles require a confirmed 2xx forward.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param enabled: ``True`` when entering Plan mode; ``False`` when
        returning to Default mode.
    :param runner_result: HTTP result returned by the runner, or ``None``
        when no runner could be reached.
    :returns: None.
    :raises OmnigentError: If no runner was reachable or the runner rejected
        the live Plan-mode update.
    """
    action = "enter Plan mode" if enabled else "exit Plan mode"
    if runner_result is None:
        raise OmnigentError(
            f"Could not {action}: no live Codex runner is available for "
            f"session {session_id!r}. Reconnect the session and try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if not 200 <= runner_result.status_code < 300:
        raise OmnigentError(
            f"Could not {action}: runner returned status "
            f"{runner_result.status_code} for session {session_id!r}. "
            f"Reconnect the session and try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )


def _require_permission_mode_forward(
    session_id: str,
    mode: str,
    runner_result: _RunnerForwardResult | None,
) -> str:
    """
    Fail when a live claude-native permission-mode switch wasn't applied.

    The mode lives in the running TUI, so persisting the label without a
    confirmed 2xx forward would let the UI claim auto mode while Claude still
    prompts on every edit. Returns the mode the runner actually reached, so
    the caller stores what the pane shows rather than what was asked for.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param mode: Requested permission mode, e.g. ``"auto"``.
    :param runner_result: HTTP result returned by the runner, or ``None``
        when no runner could be reached.
    :returns: The mode the runner reports the pane is now in — the
        requested *mode* when the runner didn't echo one back.
    :raises OmnigentError: If no runner was reachable or the runner could
        not switch the session into *mode*.
    """
    if runner_result is None:
        raise OmnigentError(
            f"Could not switch to {mode} mode: no live Claude runner is available "
            f"for session {session_id!r}. Reconnect the session and try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if not 200 <= runner_result.status_code < 300:
        # The runner's body carries why the cycle failed (e.g. the mode
        # isn't in this session's cycle); surface it so the UI banner
        # explains the failure instead of showing a bare status code.
        detail = ""
        try:
            payload = json.loads(runner_result.body)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            detail = f" {payload['detail']}"
        raise OmnigentError(
            f"Could not switch to {mode} mode for session {session_id!r}.{detail}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    try:
        body = json.loads(runner_result.body)
    except (TypeError, ValueError):
        return mode
    settled = body.get("permission_mode") if isinstance(body, dict) else None
    return settled if isinstance(settled, str) and settled else mode


def _publish_child_status_to_parent(session_id: str, status: str) -> None:
    """
    Mirror a status transition onto the session's parent stream.

    A sub-agent's ``busy`` / ``current_task_status`` on the parent's Agents
    rail comes from ``session.child_session.updated`` events. The runner
    fans those out only for children it registered in-process, so a child
    reused after a runner restart, or driven directly rather than through
    its parent, changes status without the parent's stream ever hearing of
    it. The server sees every transition in ``_session_status_cache``, so
    it republishes the child's current summary to the parent from here; a
    top-level session (no parent) publishes nothing.

    The store reads run on the ordered live-state worker so a ``running``
    → ``idle`` pair can never fan out reversed, and the event-loop caller
    only pays a queue put.

    :param session_id: Session whose cached status just changed,
        e.g. ``"conv_child123"``.
    :param status: The new status, e.g. ``"running"``. Captured here rather
        than re-read on the worker so each edge fans out its own value.
    """
    store = session_live_state.conversation_store()
    if store is None:
        return

    handoffs = session_live_state.handoff_count(session_id)

    def _fan_out() -> None:
        conv = store.get_conversation(session_id)
        if store is not session_live_state.conversation_store():
            return
        session_live_state.record_child_status(
            session_id,
            conv.parent_conversation_id if conv else None,
            _session_status_cache.get(session_id),
            handoffs=handoffs,
        )
        if conv is None or conv.parent_conversation_id is None:
            return
        parent_id = conv.parent_conversation_id
        items_by_child = store.list_latest_message_items_for_conversations([conv.id], 10)
        summary = _child_session_summary_from_conversation(
            conv,
            parent_id,
            _latest_message_preview(items_by_child.get(conv.id, [])),
            cached_status=status,
        )
        event = SessionChildSessionUpdatedEvent(
            type="session.child_session.updated",
            conversation_id=parent_id,
            child_session_id=conv.id,
            child=summary.model_dump(mode="json"),
        )
        session_stream.publish(parent_id, event.model_dump())

    session_live_state.submit("child_status_fanout", _fan_out)


def _require_codex_approval_mode_forward(
    session_id: str,
    mode: str,
    runner_result: _RunnerForwardResult | None,
) -> None:
    """
    Fail when a live codex approval-mode switch wasn't applied by the runner.

    The runner applies the mode by driving Codex's own ``/permissions`` popup
    and only returns 2xx once it confirms Codex echoed the switch. Persisting the
    label without a confirmed forward would let the picker claim a mode the TUI
    isn't in, so an explicit switch requires a reachable runner that confirmed it.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param mode: Requested approval mode, e.g. ``"read-only"``.
    :param runner_result: HTTP result returned by the runner, or ``None`` when
        no runner could be reached.
    :returns: None.
    :raises OmnigentError: If no runner was reachable or the runner rejected the
        live approval-mode update.
    """
    if runner_result is None:
        raise OmnigentError(
            f"Could not switch to {mode} approval mode: no live Codex runner is "
            f"available for session {session_id!r}. Reconnect the session and try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if not 200 <= runner_result.status_code < 300:
        # The runner's body carries why the switch failed (e.g. the codex
        # terminal isn't running, or Codex never echoed the switch); surface it
        # so the UI banner explains the failure instead of a bare status code.
        detail = ""
        try:
            payload = json.loads(runner_result.body)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            detail = f" {payload['detail']}"
        raise OmnigentError(
            f"Could not switch to {mode} approval mode for session {session_id!r}.{detail}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )


# Bound fallback assistant text while preserving multiline tracebacks and
# runner-exit diagnostics within the limit.
_FAILURE_LOG_DETAIL_MAX_CHARS: Final[int] = 4500


def _failure_log_detail(error: ErrorDetail | None) -> str:
    """Render a turn failure's reason for the log, bounded in length.

    :param error: The failure's typed detail, or ``None`` when the publisher
        attached none.
    :returns: The reason, truncated with a dropped-character count when it
        exceeds :data:`_FAILURE_LOG_DETAIL_MAX_CHARS`; ``"no detail"`` when
        ``error`` is ``None`` or carries no message.
    """
    if error is None or not error.message.strip():
        return "no detail"
    message = error.message
    if len(message) <= _FAILURE_LOG_DETAIL_MAX_CHARS:
        return message
    dropped = len(message) - _FAILURE_LOG_DETAIL_MAX_CHARS
    return f"{message[:_FAILURE_LOG_DETAIL_MAX_CHARS]}… (+{dropped} chars)"


def _notify_status_turn_end(
    session_id: str,
    *,
    response_id: str | None = None,
    status_intake: int | None = None,
) -> None:
    """Notify once for a recent completed turn, even when its status is stale."""
    if status_intake is None:
        status_intake = _next_status_intake()
    last_intake, notified_responses = _session_turn_end_notifications.get(
        session_id, (-1, deque(maxlen=_SESSION_TURN_END_HISTORY_LIMIT))
    )
    if response_id is not None and response_id in notified_responses:
        return
    if (
        status_intake is not None
        and (response_id is None or not notified_responses)
        and last_intake > status_intake
    ):
        return
    session_pull_requests.notify_turn_end(session_id)
    background_session_titles.notify_turn_end(session_id)
    if response_id is not None:
        notified_responses.append(response_id)
    _session_turn_end_notifications[session_id] = (
        max(last_intake, status_intake),
        notified_responses,
    )


def _publish_status(
    session_id: str,
    status: str,
    error: ErrorDetail | None = None,
    response_id: str | None = None,
    background_task_count: int | None = None,
    background_tasks: list[BackgroundTaskInfo] | None = None,
    blocked_on: str | None = None,
    persist_live_status: bool = True,
    scheduled_run_outcome: Literal["auto", "failed"] = "auto",
    failure_origin: str | None = None,
    failure_detail: ErrorDetail | None = None,
    failure_context: object = None,
    failure_intake: Mapping[str, str] | None = None,
    disconnect_evidence: Mapping[str, str] | None = None,
    turn_completed: bool = False,
    background_agents: list[BackgroundTaskInfo] | None = None,
    reports_turn_end: bool = False,
    status_intake: int | None = None,
    status_at_intake: str | None = None,
) -> None:
    """
    Publish a typed :class:`SessionStatusEvent` to the live stream and
    update the cache the list endpoint reads.

    ``status`` must be one of the literals on
    :class:`SessionStatusEvent` (``idle`` / ``running`` / ``waiting``
    / ``failed``); other values fail Pydantic validation rather than
    silently shipping a non-conforming wire shape (rule 15).

    Every publish site funnels through here so the in-memory
    ``_session_status_cache`` stays coherent with the SSE stream.
    Without this, paths that publish but don't write the cache —
    notably the ``external_session_status`` handler used by the
    claude-native forwarder — leave the sidebar stuck on "idle"
    while the chat itself shows "Working…".

    :param status_intake: Sequence taken when the caller read this status edge.
        A later-applied intake supersedes this edge, without undoing label writes.
        A superseded terminal edge still completes its scheduled run and notifies
        turn-end listeners without replacing the newer status.
    :param status_at_intake: Cached status before the caller awaited preparation.
    :param session_id: Session/conversation identifier.
    :param status: New session status value.
    :param error: Failure detail to forward on a ``"failed"``
        transition, e.g. ``ErrorDetail(code="runner_error",
        message="turn setup failed: ...")``. ``None`` for every
        non-failed transition. Carrying it lets clients render a
        terminal error line for SETUP-phase failures that never emit
        a ``response.failed`` event.
    :param response_id: Optional response id for terminal-backed status
        edges, e.g. ``"codex_turn_abc123"``.
    :param failure_origin: Stable slug naming the publish path behind a
        ``"failed"`` edge, e.g. ``"runner_disconnected_mid_turn"``. Every
        server-side failure logs one ERROR from here, so without it the
        dozen unrelated causes that reach this function are one
        undifferentiated signature. Ignored for non-failed edges.
    :param failure_detail: Log-only reason when a failed edge has no wire error.
        This detail is never forwarded to the status event or scheduled-run record.
    :param failure_context: Untrusted optional native evidence, normalized at
        the failure-log boundary. Malformed values cannot reject the status edge.
    :param failure_intake: Content-free observations from the failed-status intake path.
    :param disconnect_evidence: Flat string attributes describing the runner
        drop that caused a ``"failed"`` edge, logged on the failure row only.
    :param turn_completed: Whether an ``"idle"`` edge reports a turn the harness
        confirmed finished (e.g. claude-native's ``Stop`` hook), which clears a
        sticky ``failed`` like a ``running`` edge would.
    :param background_agents: Background agents a finished claude-native turn
        left running, on its ``"waiting"`` edge. Kept for snapshots until the
        next non-``waiting`` edge; ignored on every other status.
    :param reports_turn_end: Whether an ``"idle"`` edge is the caller's proof that
        a turn finished, which session triggers report as ``turn.completed``. Idle
        also marks transcript lulls, PTY quiet, stops and undelivered input, so
        only a caller holding a terminal signal sets it.
    """
    if status_intake is None:
        status_intake = _next_status_intake()
    if _session_last_applied_intake.get(session_id, 0) > status_intake:
        _logger.debug(
            "Dropping stale session status for session=%s: incoming=%s current=%s "
            "intake=%s last_applied_intake=%s",
            session_id,
            status,
            _session_status_cache.get(session_id),
            status_intake,
            _session_last_applied_intake.get(session_id, 0),
        )
        # Completion belongs to the ended turn, even when a newer turn is running.
        # The store transitions a scheduled run only while that run is still running.
        if status == "idle" and scheduled_run_outcome != "failed":
            session_live_state.persist_scheduled_run_completion(
                session_id, "succeeded", turn_completed=turn_completed
            )
            if status_at_intake in ("running", "waiting") and persist_live_status:
                _notify_status_turn_end(
                    session_id,
                    response_id=response_id if turn_completed else None,
                    status_intake=status_intake,
                )
        elif status == "failed" or scheduled_run_outcome == "failed":
            session_live_state.persist_scheduled_run_completion(
                session_id,
                "failed",
                error_code=(
                    "incomplete"
                    if scheduled_run_outcome == "failed"
                    else error.code
                    if error is not None
                    else None
                ),
                error=(
                    "runner disappeared before the turn reached a terminal state"
                    if scheduled_run_outcome == "failed"
                    else error.message
                    if error is not None
                    else None
                ),
            )
        # A newer status already won, but the ended turn's own end still reaches
        # session triggers, keyed by its response so a replay records nothing new.
        if persist_live_status and status == "idle" and reports_turn_end and response_id:
            session_triggers.notify("turn.completed", session_id, occurrence=response_id)
        elif persist_live_status and status == "failed":
            session_triggers.notify("turn.failed", session_id, occurrence=response_id)
        return
    # ``failed`` is sticky against a trailing ``idle``. A turn error is
    # terminal — it must not be silently downgraded to ``idle`` by a
    # follow-on quiescence signal. This matters for claude-native: the
    # turn-error edge comes from the ``StopFailure`` hook (→ ``failed``),
    # but the pane then goes quiet, so the PTY-activity watcher emits a
    # trailing ``idle`` ~1s later. Without this guard that ``idle`` would
    # erase the error state before the user could see it. The next
    # ``running`` edge (new activity) clears ``failed`` normally, so the
    # error persists exactly until the session does real work again. No
    # in-process flow performs a legitimate ``failed`` → ``idle``
    # transition (compaction failure publishes ``running`` → ``idle``, not
    # ``failed``), so this is a safe, harness-agnostic invariant. A confirmed
    # turn completion is the exception: it proves a later turn succeeded even
    # when its ``running`` edge never arrived, so it clears ``failed`` too.
    if (
        status == "idle"
        and not turn_completed
        and _session_status_cache.get(session_id) == "failed"
    ):
        # Session stays ``failed`` (terminal); the turn is over, so drop any
        # tracked in-flight response id rather than leaving it for the
        # snapshot to reopen a streaming bubble.
        _session_active_response_cache.pop(session_id, None)
        _session_response_opener_cache.pop(session_id, None)
        _session_forwarded_input_ids.pop(session_id, None)
        return
    previous_status = _session_status_cache.get(session_id)
    _session_status_cache[session_id] = status
    if status in ("running", "waiting"):
        from omnigent.server.startup_inputs import forget_factory_idle

        forget_factory_idle(session_id)
        _session_last_running_intake[session_id] = max(
            _session_last_running_intake.get(session_id, 0), status_intake
        )
    if previous_status != status:
        _session_last_applied_intake[session_id] = max(
            _session_last_applied_intake.get(session_id, 0), status_intake
        )
    if status not in ("running", "waiting"):
        session_live_state.record_child_status(
            session_id, None, status, handoffs=session_live_state.handoff_count(session_id)
        )
    _set_blocked_on(session_id, blocked_on)
    # Only a ``waiting`` edge names background agents; any other edge ends that wait.
    if status != "waiting":
        background_agents = None
    if background_agents:
        _session_background_agents_cache[session_id] = background_agents
    else:
        _session_background_agents_cache.pop(session_id, None)
    if previous_status != status:
        _publish_child_status_to_parent(session_id, status)
    if (
        status in ("idle", "failed")
        and previous_status in ("running", "waiting")
        and persist_live_status
    ):
        # Events an automation held while this session was busy can go out now.
        session_triggers.notify_session_idle(session_id)
    if status == "idle" and previous_status in ("running", "waiting") and persist_live_status:
        # A turn can open or merge a PR while nobody watches, and the first turn's
        # reply can name a session better than its first message did. Stops and
        # archives publish idle without persisting it, and skip both.
        _notify_status_turn_end(
            session_id,
            response_id=response_id if turn_completed else None,
            status_intake=status_intake,
        )
    if (
        status == "idle"
        and reports_turn_end
        and persist_live_status
        and (
            previous_status in ("running", "waiting")
            # A reported end counts when its running edge was never seen (a short
            # turn, or a forwarder's end after the relay's PTY idle): its response
            # ID keys it, so a replay records nothing new.
            or response_id is not None
            # A confirmed completion also clears a previous turn's late failure.
            or (turn_completed and previous_status == "failed")
        )
    ):
        # Native harnesses settle turns only through these edges, never response events.
        turn_id = response_id or _session_active_response_cache.get(session_id)
        session_triggers.notify("turn.completed", session_id, occurrence=turn_id)
    elif status == "failed" and previous_status != "failed" and persist_live_status:
        # A failure without a response may belong to an earlier turn, so it gets an
        # identity of its own rather than the active response's.
        session_triggers.notify("turn.failed", session_id, occurrence=response_id)
    # Mirror the transition onto the conversation row (best-effort,
    # deduplicated, off-loop) so replicas that don't hold this session's
    # runner tunnel serve the same sidebar status.
    if persist_live_status:
        session_live_state.persist_live_status(session_id, status)
    # Event-driven scheduled-run completion. A terminal edge (idle = the turn
    # completed; failed = it errored/disconnected) flips the conversation's
    # still-``running`` scheduled_task_run to succeeded/failed. This is the
    # primary FU-1 mechanism: the run transitions the instant the turn ends,
    # driven by the same terminal event that persists live_status — no poll.
    # The event's own ``error`` carries the failure classification, so no label
    # re-read is needed (and none of the race that would imply). A no-op for
    # the common case: interactive (non-scheduled) conversations have no
    # running run, and the reverse lookup cheaply returns None. running/waiting
    # edges are skipped entirely so the hot path pays nothing mid-turn.
    if scheduled_run_outcome == "failed":
        session_live_state.persist_scheduled_run_completion(
            session_id,
            "failed",
            error_code="incomplete",
            error="runner disappeared before the turn reached a terminal state",
        )
    elif status == "idle":
        session_live_state.persist_scheduled_run_completion(
            session_id, "succeeded", turn_completed=turn_completed
        )
    elif status == "failed":
        # Canonical server-side broken-turn signal: every server-originated
        # failed turn (runner disconnect mid-turn, setup/dispatch failure,
        # rejection) funnels through here, so log once at ERROR for the
        # dashboard. Relayed runner failures arrive via session_stream and are
        # already logged runner-side, so they don't reach this path.
        #
        # Because every cause shares this one line, the row has to carry which
        # path published it: the origin slug, the failure code, and the status
        # the session was leaving. The message keeps its "session turn failed
        # for <id>: <detail>" shape so existing detail-matching stays valid.
        origin = failure_origin or "unattributed"
        logged_error = error if error is not None else failure_detail
        failure_code = logged_error.code if logged_error is not None else "none"
        _logger.error(
            "session turn failed for %s (origin=%s code=%s prev=%s): %s",
            session_id,
            origin,
            failure_code,
            previous_status or "unknown",
            _failure_log_detail(logged_error),
            extra=debug_event(
                "session_turn_failed",
                session_id=session_id,
                origin=origin,
                code=failure_code,
                previous_status=previous_status or "unknown",
                response_id=response_id,
                active_response_id_at_failure=_session_active_response_cache.get(session_id),
                cached_background_task_count=_session_background_task_count_cache.get(session_id),
                **failure_log_attributes(failure_context),
                **(failure_intake or {}),
                **(disconnect_evidence or {}),
            ),
        )
        session_live_state.persist_scheduled_run_completion(
            session_id,
            "failed",
            error_code=error.code if error is not None else None,
            error=error.message if error is not None else None,
        )
    # Track the in-flight response id for snapshot-based reconnect (see
    # _session_active_response_cache). A running/waiting edge that names a
    # turn opens it; any idle/failed edge closes it.
    if status in ("running", "waiting"):
        if response_id is not None:
            _session_active_response_cache[session_id] = response_id
    else:
        _session_active_response_cache.pop(session_id, None)
        _session_response_opener_cache.pop(session_id, None)
        _session_forwarded_input_ids.pop(session_id, None)
    # Keep the background-shell tally sticky alongside the status (see the
    # cache's declaration). A ``Stop`` hook reports an authoritative count
    # (``None`` is never sent by it): a positive count sets the tally, and
    # an explicit ``0`` clears it so a finished background shell drops the
    # indicator on the next turn end. ``None`` means "no information" (the
    # trailing PTY-activity ``idle`` carries none) and must NOT wipe the
    # count the Stop hook just published. A new ``running`` turn does NOT clear
    # it either — background shells outlive turn boundaries, so the tally
    # persists across the turn (the composer pill stays lit alongside the
    # working shimmer) until the next authoritative count. Only a failure
    # clears it: a dead session may never post another count to drop a stale
    # tally.
    # The per-shell detail rides in lockstep with the count: they arrive on the
    # same Stop edge, so an authoritative count owns both caches (a positive
    # count stores the detail — possibly empty when a runner sent count-only —
    # and a ``0`` / failure clears it). ``None`` leaves both untouched.
    if background_task_count is not None:
        _store_background_task_tally(session_id, background_task_count, background_tasks)
    elif status == "failed":
        _store_background_task_tally(session_id, 0, None)
    event = SessionStatusEvent(
        type="session.status",
        conversation_id=session_id,
        status=status,  # type: ignore[arg-type]
        response_id=response_id,
        error=error,
        background_task_count=background_task_count,
        background_tasks=background_tasks,
        background_agents=background_agents or None,
        blocked_on=blocked_on,
    )
    payload = event.model_dump()
    if response_id is None:
        payload.pop("response_id", None)
    if background_task_count is None:
        payload.pop("background_task_count", None)
    # Only put detail on the wire when there's something to show — an absent or
    # empty list stays off (the count alone drives the pill; the client clears
    # its detail when the count clears).
    if not background_tasks:
        payload.pop("background_tasks", None)
    if not background_agents:
        payload.pop("background_agents", None)
    if blocked_on is None:
        payload.pop("blocked_on", None)
    session_stream.publish(session_id, payload)


def reconcile_orphaned_running_status(
    session_id: str,
    conversation_store: ConversationStore,
    stale_before: int,
    *,
    host_session_recoverer: HostSessionRecoverer | None = None,
) -> bool:
    """
    Settle a session that reads ``running`` but whose runner is
    confirmed gone down to a non-running resting state.

    A ``running`` live-status is only meaningful while a runner is
    actually executing the turn. When the runner (and its host) have
    dropped past the liveness window — a server replica that restarted
    and outlived the runner, a crashed host, a graceful disconnect
    mid-turn — the persisted ``running`` is stale: no executor will
    ever emit the terminal edge that would clear it, so it sticks
    forever. The sidebar then shows a turn that isn't happening, and
    ``stop_session`` reports a success it never delivered.

    This is the lazy-on-read backstop for that stale state. The store performs
    one conditional transition so a fresh liveness stamp or terminal status
    written by another replica wins the race. A successful transition updates
    the local cache and stream without issuing a second status write, and
    classifies any associated scheduled run as failed/incomplete.

    :param session_id: Session/conversation identifier to settle.
    :param conversation_store: Store performing the conditional transition.
    :param stale_before: Runner stamps at or after this epoch are fresh.
    :returns: Whether this call performed the transition.
    """
    interrupted = (
        conversation_store.get_conversation(session_id)
        if host_session_recoverer is not None
        else None
    )
    if not conversation_store.settle_orphaned_live_status(session_id, stale_before):
        return False
    if interrupted is not None and host_session_recoverer is not None:
        host_session_recoverer.record_interruption(interrupted)
        if host_session_recoverer.enabled(interrupted.host_id):
            recovery = conversation_store.get_session_recovery(session_id)
            if (
                recovery is not None
                and recovery.host_id == interrupted.host_id
                and recovery.runner_id == interrupted.runner_id
                and recovery.phase in {"pending", "launching", "dispatching", "submitted"}
            ):
                return True
    _publish_status(
        session_id,
        "idle",
        persist_live_status=False,
        scheduled_run_outcome="failed",
    )
    return True


def _truncate_label(value: str, limit: int = _LABEL_VALUE_MAX_LEN) -> str:
    """Truncate a label value to fit the ``conversation_labels.value`` column.

    Long failure messages (tracebacks, 5xx bodies) overflow the column and
    cause a ``DataError`` that silently drops the error reason. Error messages
    front-load their signal, so keeping the head and appending an ellipsis
    preserves the useful part while flagging that more was dropped. The store
    clamps again as a final guard, but truncating here keeps the marker and
    makes the call site directly testable.

    :param value: The raw string to truncate.
    :param limit: Maximum length, e.g. ``120`` for one part of a composed
        label. Defaults to the column width.
    :returns: ``value`` unchanged if it already fits, else the head trimmed to
        ``limit`` with a trailing ``…`` to signal truncation.
    """
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


# Marks the log lines dropped between a runner exit's summary and its cause.
_ELIDED_LOG_LINES_MARKER = "\n…\n"
# Shortest summary kept ahead of that line, e.g. "runner process exited with code 1".
_RUNNER_EXIT_SUMMARY_MIN_CHARS = 40
_RUNNER_NON_ERROR_LOG_LINE_RE = re.compile(
    r"^(?:DEBUG|INFO|WARN(?:ING)?)\s+\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s"
)


def _truncate_error_message_label(message: str) -> str:
    """Fit a failure message into one label, keeping a runner exit's cause.

    A host's runner-exit report is a summary, then the runner's log tail under
    :data:`RUNNER_LOG_TAIL_HEADING`. Keep the last failure line ahead of
    trailing upload or cleanup diagnostics, falling back to the final log
    line when no cause is available. Any other message is head-truncated by
    :func:`_truncate_label`.

    :param message: The failure message, e.g. ``"runner process exited with
        code 1 (log on host: ~/x.log)\\n--- runner log tail ---\\n...\\nerror: boom"``.
    :returns: ``message`` unchanged if it fits, else a value no longer than the
        label column.
    """
    if len(message) <= _LABEL_VALUE_MAX_LEN:
        return message
    summary, heading, tail = message.partition(f"\n{RUNNER_LOG_TAIL_HEADING}\n")
    tail_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    if not heading or not tail_lines:
        return _truncate_label(message)
    cause_line = next(
        (line for line in reversed(tail_lines) if not _RUNNER_NON_ERROR_LOG_LINE_RE.match(line)),
        tail_lines[-1],
    )
    budget = _LABEL_VALUE_MAX_LEN - len(_ELIDED_LOG_LINES_MARKER)
    summary_reserve = min(len(summary), _RUNNER_EXIT_SUMMARY_MIN_CHARS)
    cause_line = _truncate_label(cause_line, budget - summary_reserve)
    summary = _truncate_label(summary, budget - len(cause_line))
    return f"{summary}{_ELIDED_LOG_LINES_MARKER}{cause_line}"


# Failures that stop a turn because its host or runner went away, not because the
# task failed; the Inbox asks the user to resume these.
RUN_INTERRUPTION_ERROR_CODES = frozenset(
    {"runner_disconnected", "runner_interrupted", "session_recovery_failed"}
)


async def _persist_session_status_error_labels(
    session_id: str,
    error: ErrorDetail | None,
    conversation_store: ConversationStore,
    *,
    owner_runner_id: str | None = None,
    agent_name: str | None = None,
    item_id: str | None = None,
    keep_run_interruption: bool = False,
    status_intake: int | None = None,
) -> None:
    """
    Persist or clear the reload-visible failure detail for a session status.

    ``session.status`` is an SSE edge, so its ``error`` object disappears on
    reload. Terminal-native sessions can fail before any transcript item is
    written, so store the latest failure detail as runner-owned labels and let
    snapshots project it as ``last_task_error``. Empty string clears stale
    values because the label store is upsert-only.

    :param session_id: Session/conversation identifier.
    :param error: Failure detail from a ``session.status: failed`` edge, or
        ``None`` to clear stale error labels on subsequent activity.
    :param conversation_store: Store used to upsert labels.
    :param owner_runner_id: Runner this failure belongs to, so a later exit from a
        replacement runner surfaces its own startup failure instead of this cause.
        Callers pass the runner they already hold; ``None`` leaves it unattributed.
    :param agent_name: Agent responsible for this failure, captured before a rebind.
    :param item_id: Persisted item a ``runner_rejected_event`` failure refers to, so
        a client whose POST answer was lost can match the refusal to its own send.
    :param keep_run_interruption: Leave the run-interruption marker when clearing,
        because the runner's return does not show that the turn continued.
    :param status_intake: Intake of the status edge this write records, so it is
        skipped once a write for a newer edge has run. ``None`` is a fresh intake.
    """
    # Structured fields are optional (present only when the runner classified
    # the failure). Always write all keys — empty when absent — because the
    # label store is upsert-only and a stale title/cause from a prior failure
    # must not leak onto a later, unclassified one.
    updates = (
        {
            _LAST_TASK_ERROR_AT_LABEL_KEY: str(int(time.time())),
            _LAST_TASK_ERROR_CODE_LABEL_KEY: _truncate_label(error.code),
            _LAST_TASK_ERROR_MESSAGE_LABEL_KEY: _truncate_error_message_label(error.message),
            _LAST_TASK_ERROR_AGENT_NAME_LABEL_KEY: _truncate_label(agent_name or ""),
            _LAST_TASK_ERROR_TITLE_LABEL_KEY: _truncate_label(error.title or ""),
            _LAST_TASK_ERROR_CAUSE_LABEL_KEY: _truncate_label(error.cause or ""),
            _LAST_TASK_ERROR_REMEDIATION_LABEL_KEY: _truncate_label(error.remediation or ""),
            _LAST_TASK_ERROR_ITEM_ID_LABEL_KEY: _truncate_label(item_id or ""),
            _LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY: _truncate_label(owner_runner_id or ""),
        }
        if error is not None
        else {
            _LAST_TASK_ERROR_AT_LABEL_KEY: "",
            _LAST_TASK_ERROR_CODE_LABEL_KEY: "",
            _LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "",
            _LAST_TASK_ERROR_AGENT_NAME_LABEL_KEY: "",
            _LAST_TASK_ERROR_TITLE_LABEL_KEY: "",
            _LAST_TASK_ERROR_CAUSE_LABEL_KEY: "",
            _LAST_TASK_ERROR_REMEDIATION_LABEL_KEY: "",
            _LAST_TASK_ERROR_ITEM_ID_LABEL_KEY: "",
            _LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY: "",
        }
    )
    if error is not None:
        interrupted = error.code in RUN_INTERRUPTION_ERROR_CODES
        updates[RUN_INTERRUPTED_AT_LABEL_KEY] = (
            updates[_LAST_TASK_ERROR_AT_LABEL_KEY] if interrupted else ""
        )
    elif not keep_run_interruption:
        updates[RUN_INTERRUPTED_AT_LABEL_KEY] = ""
    if status_intake is None:
        status_intake = _next_status_intake()
    write_lock = _session_error_label_locks.get(session_id)
    if write_lock is None:
        write_lock = _session_error_label_locks[session_id] = _ErrorLabelWriteLock()
    write_lock.writers += 1
    try:
        async with write_lock.lock:
            if _session_error_label_intake.get(session_id, 0) > status_intake:
                return
            _session_error_label_intake[session_id] = status_intake
            # Joined, so a cancelled caller still holds the lock until its write lands.
            await to_thread_joined(conversation_store.set_labels, session_id, updates)
    except Exception:  # noqa: BLE001
        _logger.exception(
            "Failed to persist session status error labels for %s",
            session_id,
            extra={"session_id": session_id},
        )
    finally:
        write_lock.writers -= 1
        if not write_lock.writers:
            _session_error_label_locks.pop(session_id, None)


def _last_task_error_from_labels(labels: Mapping[str, str]) -> dict[str, str] | None:
    """
    Project runner-owned failure labels into the typed API error shape.

    Terminal/native runtimes can fail before they write any transcript item,
    so the session-status relay stores the latest failure as durable labels.
    This helper is the single server-side boundary where those internal labels
    become public ``last_task_error`` data for snapshots and child summaries.

    :param labels: Conversation labels, usually after closed-status projection.
    :returns: ``{"code": "...", "message": "..."}`` plus any recorded structured
        field (``agent_name``, ``title``, ``cause``, ``remediation``, ``item_id``),
        or ``None`` when either required value is absent/cleared.
    """
    raw_error_code = labels.get(_LAST_TASK_ERROR_CODE_LABEL_KEY)
    raw_error_message = labels.get(_LAST_TASK_ERROR_MESSAGE_LABEL_KEY)
    if raw_error_code and raw_error_message:
        error: dict[str, str] = {
            "code": classify_native_turn_error(raw_error_code, raw_error_message),
            "message": raw_error_message,
        }
        for key, label in (
            ("agent_name", _LAST_TASK_ERROR_AGENT_NAME_LABEL_KEY),
            ("title", _LAST_TASK_ERROR_TITLE_LABEL_KEY),
            ("cause", _LAST_TASK_ERROR_CAUSE_LABEL_KEY),
            ("remediation", _LAST_TASK_ERROR_REMEDIATION_LABEL_KEY),
            ("item_id", _LAST_TASK_ERROR_ITEM_ID_LABEL_KEY),
        ):
            value = labels.get(label)
            if value:
                error[key] = value
        return error
    return None


def _last_task_error_runner_id_from_labels(labels: Mapping[str, str]) -> str | None:
    """Return the runner that owned the persisted failure, or ``None`` if unknown.

    Older causes (and manually seeded labels) carry no owner, so ``None`` means
    "attribute to the current runner" — the conservative choice that preserves
    an existing cause rather than overwriting it.
    """
    return labels.get(_LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY) or None


def _publish_terminal_pending(session_id: str, pending: bool) -> None:
    """
    Publish a typed :class:`SessionTerminalPendingEvent` and update the
    cache the snapshot reads.

    Every relay site that changes the terminal-spin-up flag funnels
    through here so the in-memory ``_session_terminal_pending_cache``
    stays coherent with the SSE stream — a client connecting
    mid-spin-up seeds the spinner from the snapshot's
    ``terminal_pending`` field, while already-connected clients update
    live off this event.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param pending: ``True`` while the runner is auto-creating the
        terminal; ``False`` once it lands or auto-create fails.
    """
    # Store only ``True`` entries; delete on clear so the cache never
    # accumulates stale ``False`` entries for every terminal-first session
    # that has ever completed spin-up. The snapshot getter uses
    # ``.get(id, False)`` so absent == False.
    if pending:
        _session_terminal_pending_cache[session_id] = True
    else:
        _session_terminal_pending_cache.pop(session_id, None)
    event = SessionTerminalPendingEvent(
        type="session.terminal_pending",
        conversation_id=session_id,
        pending=pending,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_sandbox_status(*args: Any, **kwargs: Any) -> None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._publish_sandbox_status(*args, **kwargs)


_SANDBOX_LAUNCH_LOG_REASON_MAX_CHARS = 200


def _one_line_bounded(text: str, max_chars: int) -> str:
    """Collapse launcher text to one printable line with a bounded prefix."""
    line = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    if len(line) > max_chars:
        line = line[: max_chars - 1] + "…"
    return line


def _publish_sandbox_status_impl(
    session_id: str,
    stage: str,
    error: str | None = None,
    *,
    provider: str | None = None,
    details: str | None = None,
) -> None:
    """
    Publish a typed :class:`SessionSandboxStatusEvent` and update the
    cache the snapshot reads.

    Every stage transition of a managed-sandbox launch funnels through
    here so the in-memory ``_session_sandbox_status_cache`` stays
    coherent with the SSE stream — a client opening the session
    mid-launch seeds its progress indicator from the snapshot's
    ``sandbox_status`` field, while already-connected clients update
    live off this event. Thread-safe (``session_stream.publish`` is a
    thread-safe broadcast and the cache write is a single dict
    assignment), so the launch pipeline may call this from the worker
    thread its sandbox exec steps run on.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param stage: The launch stage just entered, e.g.
        ``"provisioning"`` — one of
        :data:`omnigent.server.schemas.SandboxLaunchStage`.
    :param error: Failure detail when *stage* is ``"failed"``, e.g.
        ``"managed sandbox launch failed: spend limit reached"``.
        ``None`` for non-terminal stages.
    :param provider: Sandbox provider being launched, e.g. ``"arclet"``.
        Later stages keep the cached launch's provider when omitted.
    :param details: What the user needs to do when *stage* is
        ``"action_required"``, e.g. ``"Sign in on your laptop."``. ``None`` for
        other stages.
    """
    from omnigent.server.scheduled.telemetry import start_fire_stage

    if stage in {"provisioning", "cloning", "action_required"}:
        start_fire_stage("sandbox_create", session_id=session_id)
    elif stage == "starting":
        start_fire_stage("sandbox_registration", session_id=session_id)
    elif stage == "connecting":
        start_fire_stage("runner_start", session_id=session_id)
    previous = _session_sandbox_status_cache.get(session_id)
    status = SandboxStatus.model_validate(
        {
            "stage": stage,
            "error": error,
            "provider": provider or (previous.provider if previous else None),
            "details": details if stage == "action_required" else None,
        }
    )
    log = _logger.error if stage == "failed" else _logger.info
    log(
        "Managed sandbox launch stage: %s",
        stage,
        extra=debug_event(
            "sandbox_launch_failed" if stage == "failed" else "sandbox_launch_stage",
            session_id=session_id,
            stage=(previous.stage if previous else "unknown") if stage == "failed" else stage,
            # Every stage row names the sandbox, even when the launch's host never connects.
            provider=status.provider,
            # Launcher text can name the owner, so the log keeps only a bounded prefix.
            error=(
                _one_line_bounded(error, _SANDBOX_LAUNCH_LOG_REASON_MAX_CHARS)
                if stage == "failed" and error
                else None
            ),
        ),
    )
    # "ready" evicts launch state; failures stay cached (like ManagedLaunchTracker)
    # so a reload after a dead launch still shows the reason.
    if status.stage == "ready":
        _session_sandbox_status_cache.pop(session_id, None)
    else:
        _session_sandbox_status_cache[session_id] = status
    event = SessionSandboxStatusEvent(
        type="session.sandbox_status",
        conversation_id=session_id,
        stage=status.stage,
        error=status.error,
        provider=status.provider,
        details=status.details,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_mcp_startup(session_id: str, servers: dict[str, McpServerStartup]) -> None:
    """
    Publish a typed :class:`SessionMcpStartupEvent` to the live stream.

    Fired when a native forwarder reports harness MCP-server startup
    progress via ``external_mcp_startup``, so the web UI can show
    per-server startup state while the harness boots instead of an
    apparently hung session. Also updates the snapshot cache so a client
    opening the session mid-startup seeds the band from the snapshot's
    ``mcp_startup`` field; a map with nothing left to show — empty, or
    every server ``ready`` — evicts the cache entry, mirroring the web
    store's all-ready clear so a reloading client never seeds a band
    that renders nothing.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param servers: Latest per-server startup map, e.g.
        ``{"safe": McpServerStartup(status="starting", error=None)}``.
    """
    if any(record.status != "ready" for record in servers.values()):
        _session_mcp_startup_cache[session_id] = servers
    else:
        _session_mcp_startup_cache.pop(session_id, None)
    event = SessionMcpStartupEvent(
        type="session.mcp_startup",
        conversation_id=session_id,
        servers=servers,
    )
    session_stream.publish(session_id, event.model_dump())


def _publish_model_options(session_id: str) -> None:
    """
    Publish a typed :class:`SessionModelOptionsEvent` to the live stream.

    Fired when a background runner catalog fetch populates the per-session
    model-options cache. Connected clients re-read the session snapshot and
    apply its cache-backed ``model_options`` field.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    """
    event = SessionModelOptionsEvent(
        type="session.model_options",
        conversation_id=session_id,
    )
    session_stream.publish(session_id, event.model_dump())


def _invalidate_runner_backed_snapshot_state(
    session_id: str,
    *,
    cancel_inflight: bool,
    drop_model_options: bool,
) -> None:
    """
    Drop runner-derived session snapshot overlays for one session.

    Keep model catalogs visible while refreshing or while the session sleeps.
    Runner teardown cancels in-flight requests so late results cannot replace
    catalogs fetched from a newer runner.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param cancel_inflight: Whether to cancel currently-running fetches.
        Use ``True`` when a runner disconnects; use ``False`` for browser
        refreshes so concurrent page-load callers do not cancel each other.
    :param drop_model_options: Drop the cached catalog outright instead of
        marking it stale. Pass ``True`` only when it can be re-fetched
        right away (refresh with a live runner) or no longer belongs to
        the session (agent switch); ``False`` keeps it serving while the
        session has no runner.
    """
    from omnigent.server.smart_routing import invalidate_runner_catalog

    # Routing's candidate catalog is runner-derived too: a rebind or a relaunch
    # can change which models the session can be switched onto, so it must not
    # keep routing off the previous runner's list.
    invalidate_runner_catalog(session_id)
    if drop_model_options:
        _model_options_cache.pop(session_id, None)
        _model_options_stale.discard(session_id)
    else:
        _model_options_stale.add(session_id)
    if cancel_inflight:
        codex_inflight = _model_options_inflight.pop(session_id, None)
        if codex_inflight is not None:
            codex_inflight.cancel()


def _publish_changed_files_invalidated(session_id: str, environment_id: str = "default") -> None:
    """
    Publish a coarse filesystem-change invalidation to the live stream.

    The event tells web clients to refetch visible filesystem views
    for the environment instead of polling the tree while a session is
    active. It is intentionally coarse because git-mode workspaces can
    only answer "the working tree changed" cheaply, not per-directory
    deltas.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param environment_id: Environment resource id,
        e.g. ``"default"``.
    """
    session_stream.publish(
        session_id,
        {
            "type": "session.changed_files.invalidated",
            "session_id": session_id,
            "environment_id": environment_id,
        },
    )


def _publish_interrupted(session_id: str, response_id: str | None = None) -> None:
    """
    Publish a ``session.interrupted`` event to the live stream.

    The event is co-emitted with ``response.incomplete`` (reason
    ``"user_interrupt"``) by the runtime cancel handler so off-the-
    shelf Responses parsers still close cleanly. This helper is
    responsible only for the session-level signal — not the
    response-level one.

    :param session_id: The session/conversation identifier whose
        stream should receive the event, e.g. ``"conv_abc123"``.
    :param response_id: Optional response id for terminal-backed
        interrupted turns, e.g. ``"codex_turn_abc123"``.
    """
    event = SessionInterruptedEvent(
        type="session.interrupted",
        data=SessionInterruptedPayload(
            requested_at=int(time.time()),
            response_id=response_id,
        ),
    )
    payload = event.model_dump()
    if response_id is None:
        data = payload.get("data")
        if isinstance(data, dict):
            data.pop("response_id", None)
    session_stream.publish(session_id, payload)


async def _stop_superseded_loops(session_id: str, conversation_store: ConversationStore) -> None:
    """Retire loops after a move without making its success depend on loop cleanup."""
    from omnigent.stores.conversation_store import LOOP_TIMER_SUPERSEDED_LABEL_KEY

    try:
        await asyncio.to_thread(
            conversation_store.set_labels, session_id, {LOOP_TIMER_SUPERSEDED_LABEL_KEY: "1"}
        )
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to stop loops after moving session %s; stop them in the old session",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _publish_session_superseded(
    session_id: str,
    target_conversation_id: str,
    *,
    reason: SupersessionReason = "clear",
) -> None:
    """
    Publish a ``session.superseded`` event to the live stream.

    Emitted when a Claude ``/clear`` rotates a session away (see
    ``_post_clear_supersession`` in
    ``omnigent/claude_native_forwarder.py``): a client actively viewing
    ``session_id`` follows to ``target_conversation_id``. Live-only —
    there is no SSE replay, so a client connecting after the rotation
    relies on the persisted notice message instead.

    :param session_id: The superseded (old) conversation id whose stream
        should receive the event, e.g. ``"conv_old"``.
    :param target_conversation_id: The conversation to redirect to, e.g.
        ``"conv_new"``.
    :param reason: The command that moved the session, e.g. ``"clear"``.
    """
    event = SessionSupersededEvent(
        type="session.superseded",
        conversation_id=session_id,
        target_conversation_id=target_conversation_id,
        reason=reason,
    )
    session_stream.publish(session_id, event.model_dump())
    # Discard any unconsumed pending inputs on the superseded session — notably
    # the ``/clear`` the user typed in the web UI. ``/clear`` is never mirrored
    # back as a committed item (the session rotated away), so its pending entry
    # would otherwise linger forever as a stuck optimistic bubble, re-hydrating
    # from the snapshot on every reload of the old chat. Live viewers already
    # drop the bubble on the ``session.superseded`` event above; this stops it
    # coming back. We deliberately do NOT emit ``session.input.consumed`` (that
    # would commit ``/clear`` as a user message) — the persisted clear notice
    # already explains the rotation, so the input is simply abandoned.
    discarded = 0
    while pending_inputs.resolve_oldest(session_id) is not None:
        discarded += 1
    if discarded:
        _logger.info(
            "Discarded %d unconsumed pending input(s) on superseded session %s",
            discarded,
            session_id,
            extra={"session_id": session_id},
        )


def _publish_btw_sidechat(
    session_id: str,
    *,
    question: str,
    answer: str,
    truncated: bool,
) -> None:
    """
    Publish a transient ``session.btw_sidechat`` overlay to the live stream.

    Emitted when the claude-native forwarder scrapes a settled ``/btw``
    side-chat from the pane (see ``_relay_btw_overlay`` in the
    claude-native forwarder). Broadcast-only: nothing is written to the
    conversation store, so the ephemeral exchange never lands in the main
    transcript. Live viewers render a dismissable overlay; a client that
    connects later never sees it (no SSE replay), matching the terminal
    overlay's Escape-to-close, leave-no-history behavior.

    ``/btw`` is never committed as a user turn (no ``session.input.consumed``
    is emitted); the overlay carries the request text instead. A web ``/btw``
    is not queued as a pending input either, so nothing is settled here: a
    message queued meanwhile keeps its entry, and the web client drops its own
    optimistic bubble on this event.

    :param session_id: Conversation id whose stream receives the event.
    :param question: The ``/btw`` request line as typed.
    :param answer: The side-chat answer text.
    :param truncated: True when the pane clipped a longer answer.
    """
    event = SessionBtwSidechatEvent(
        type="session.btw_sidechat",
        conversation_id=session_id,
        question=question,
        answer=answer,
        truncated=truncated,
    )
    session_stream.publish(session_id, event.model_dump())


def _codex_side_chat_resume_supported(
    parent: Conversation | None,
    runner_router: RunnerRouter | None,
    host_registry: HostRegistry | None,
) -> bool:
    """Prefer the connected parent runner's report over its host's build support."""
    from omnigent.host.frames import CAP_CODEX_SIDE_CHAT_RESUME

    if parent is None:
        return False
    if (
        parent.runner_id is not None
        and runner_router is not None
        and runner_router.runner_is_online(parent.runner_id)
    ):
        return runner_router.runner_has_capability(parent.runner_id, CAP_CODEX_SIDE_CHAT_RESUME)
    host = host_registry.get(parent.host_id) if host_registry and parent.host_id else None
    return host is not None and CAP_CODEX_SIDE_CHAT_RESUME in host.hello.capabilities


def _runner_supports_side_chat_settings(
    parent: Conversation | None,
    tunnel_registry: TunnelRegistry | None,
) -> bool:
    """Use the parent runner's advertised support; a child's runner binding may be stale."""
    from omnigent.harnesses.codex_native.side_chat import CAP_SIDE_CHAT_SETTINGS

    if tunnel_registry is None or parent is None or not parent.runner_id:
        return False
    connection = tunnel_registry.get(parent.runner_id)
    return connection is not None and CAP_SIDE_CHAT_SETTINGS in connection.hello.capabilities


async def _get_runner_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient | None:
    """Call-time proxy so a ``sessions._get_runner_client`` patch is honored here.

    The real body lives on the ``sessions`` facade (as the ``_impl`` alias); tests
    patch the facade attribute, so sibling callers must resolve it there at call
    time rather than binding the pre-split local copy.
    """
    from omnigent.server.routes import sessions as _facade

    return await _facade._get_runner_client(*args, **kwargs)


async def _get_runner_client_impl(
    session_id: str,
    runner_router: RunnerRouter | None,
    *,
    conversation: Conversation | None = None,
    for_control: bool = False,
    label_keys: tuple[str, ...] | None = None,
    raise_wrong_replica: bool = False,
    ancestry: dict[str, Conversation | None] | None = None,
    agents_by_id: Mapping[str, Agent] | None = None,
) -> httpx.AsyncClient | None:
    """
    Get an HTTP client for the runner bound to a session.

    Uses the ``RunnerRouter`` to resolve the pinned runner. Falls
    back to the in-process runner client for test setups.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_router: The ``RunnerRouter`` instance, or
        ``None`` for in-process setups.
    :param conversation: An already-loaded conversation to reuse for routing.
    :param for_control: Route stop, interrupt, and teardown without admitting execution.
    :param label_keys: Labels for control routing, including ancestor lookups.
    :param raise_wrong_replica: Re-raise wrong-replica errors and default to routing labels.
    :returns: An ``httpx.AsyncClient`` pointed at the runner,
        or ``None`` if no runner is available.
    """
    from omnigent.runtime import get_runner_client
    from omnigent.server.runtime_compatibility import RuntimeSupportError

    if runner_router is not None:
        try:
            resolve: Callable[..., RoutedRunner] = (
                runner_router.client_for_session_control
                if for_control
                else runner_router.client_for_session_resources
            )
            if not for_control and agents_by_id is not None:
                resolve = partial(resolve, agents_by_id=agents_by_id)
            if for_control:
                if ancestry is not None:
                    resolve = partial(resolve, ancestry=ancestry)
                if label_keys is None and raise_wrong_replica:
                    label_keys = ROUTING_LABEL_KEYS
                if label_keys is not None:
                    resolve = partial(resolve, label_keys=label_keys)
            if conversation is None:
                routed = await asyncio.to_thread(resolve, session_id)
            else:
                routed = await asyncio.to_thread(resolve, session_id, conversation=conversation)
            return routed.client
        except (LookupError, httpx.HTTPError, OmnigentError) as exc:
            if raise_wrong_replica and isinstance(exc, WrongReplicaError):
                raise
            if isinstance(exc, RuntimeSupportError) or (
                isinstance(exc, OmnigentError) and exc.code == ErrorCode.RUNNER_CAPABILITY_MISMATCH
            ):
                raise
            _logger.debug(
                "No runner bound for session=%s",
                session_id,
                extra={"session_id": session_id},
            )
            return None
    return cast("httpx.AsyncClient | None", get_runner_client())


async def _query_host_runner_status(
    host_conn: HostConnection,
    host_registry: HostRegistry,
    runner_id: str,
) -> str | None:
    """
    Ask the host for this runner's liveness or bounded pending-sign-in state.

    The host owns runner-process liveness (it holds the ``Popen``), so it
    can answer the one question the server's tunnel registry cannot: is an
    absent-from-the-tunnel runner still coming (booting) or gone for good
    (stopped, crashed, or lost to a host restart)? Used before the connect
    grace so the dispatch path waits only for a runner that is coming.

    :param host_conn: Live host connection to query.
    :param host_registry: Registry used to enqueue the outbound frame.
    :param runner_id: Runner to ask about, e.g. ``"runner_abc123..."``.
    :returns: ``"alive"``, ``"sign_in_pending"``, ``"dead"``, or ``"unknown"``; or
        ``None`` when the host didn't reply in time, the connection
        dropped, or the host is too old to support the query. ``None``
        means "no authoritative answer" — the caller falls back to the
        plain connect grace, preserving the prior blind-wait behavior.
    """
    from omnigent.host.frames import HostRunnerStatusFrame, encode_host_frame
    from omnigent.server.routes import sessions as _facade

    request_id = secrets.token_hex(8)
    future: asyncio.Future[dict[str, str | None]] = asyncio.get_running_loop().create_future()
    host_conn.pending_runner_status[request_id] = future
    frame = encode_host_frame(HostRunnerStatusFrame(request_id=request_id, runner_id=runner_id))
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError:
            return None
        result = await asyncio.wait_for(
            future,
            timeout=_facade._HOST_RUNNER_STATUS_TIMEOUT_S,
        )
    except TimeoutError:
        return None
    except Exception:  # noqa: BLE001
        # Defensive: this query only ever *speeds up* the connect grace, so
        # any unexpected failure (e.g. the future resolved with an error)
        # must degrade to "no verdict" and fall back to the wait rather than
        # break the message POST. CancelledError is a BaseException and still
        # propagates, so the race helper's cancel/drain is unaffected.
        _logger.warning(
            "host.runner_status query for runner %s failed; falling back to grace",
            runner_id,
            exc_info=True,
        )
        return None
    finally:
        host_conn.pending_runner_status.pop(request_id, None)
    return result.get("status")


async def _wait_for_runner_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._wait_for_runner_client(*args, **kwargs)


async def _wait_for_runner_client_impl(
    session_id: str,
    runner_router: RunnerRouter | None,
    tunnel_registry: TunnelRegistry | None,
    *,
    runner_id: str | None,
    timeout_s: float,
    runner_exit_reports: RunnerExitReports | None = None,
) -> httpx.AsyncClient | None:
    """
    Wait until a runner connects, then resolve the session's runner client.

    The tunnel registry owns the event-driven "runner connected" signal.
    After that signal fires, this helper intentionally resolves through
    :func:`_get_runner_client` instead of constructing a client directly
    from the registry session: the router re-checks the conversation's
    current ``runner_id`` binding and preserves the existing ownership /
    capability checks.

    When ``runner_exit_reports`` is supplied, the wait also ends the
    moment the daemon reports this runner died (``host.runner_exited``).
    That report is the authoritative "this runner is busted" signal — a
    crashed runner can never connect, so waiting out ``timeout_s`` would
    only delay the caller's failure handling. Returning ``None`` on the
    report (same as a timeout) lets the caller persist the failure the
    instant we are convinced, neither speculatively early nor a full
    timeout late.

    A lookup that misses right after the connect is retried a few times
    (:func:`_resolve_connected_runner_client`): the binding the router checks
    can settle just after the tunnel registers, and giving up then reports a
    healthy runner as failed. The retries share ``timeout_s`` with the connect
    wait; no lookup starts or result is accepted after that budget expires.
    The outcome is logged once as ``runner_client_wait``.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_router: The ``RunnerRouter`` instance, or ``None`` for
        in-process test setups.
    :param tunnel_registry: The server's ``TunnelRegistry`` instance, or
        ``None`` in test setups without runner tunnels.
    :param runner_id: Runner id expected to connect, e.g.
        ``"runner_0123456789abcdef"``.
    :param timeout_s: Maximum seconds for the connect wait and the client
        lookups together, e.g. ``3.0``.
    :param runner_exit_reports: Crash-report store consulted to abort the
        wait early when this runner is reported dead. ``None`` keeps the
        plain wait-to-timeout behavior.
    :returns: A runner HTTP client if one becomes available, otherwise
        ``None`` (timed out, the runner was reported dead, or it connected
        but no client could be resolved before the deadline).
    """
    if runner_id is None:
        return None
    if tunnel_registry is None:
        return await _get_runner_client(session_id, runner_router)
    started = time.monotonic()
    try:
        session = await _await_runner_connect(
            tunnel_registry,
            runner_id,
            timeout_s=timeout_s,
            runner_exit_reports=runner_exit_reports,
        )
    except asyncio.CancelledError:
        record_runner_connect_wait(time.monotonic() - started, "cancelled")
        raise
    except Exception:
        record_runner_connect_wait(time.monotonic() - started, "error")
        raise
    record_runner_connect_wait(
        time.monotonic() - started, "connected" if session is not None else "not_connected"
    )
    client: httpx.AsyncClient | None = None
    attempts = 0
    if session is not None:
        client, attempts = await _resolve_connected_runner_client(
            session_id,
            runner_router,
            runner_id=runner_id,
            deadline=started + timeout_s,
            runner_exit_reports=runner_exit_reports,
        )
    if client is not None:
        outcome = "resolved"
    elif session is not None:
        outcome = "connected_but_unresolved"
    else:
        outcome = "never_connected"
    waited_s = time.monotonic() - started
    log = _logger.warning if outcome == "connected_but_unresolved" else _logger.info
    log(
        "Runner %s for session %s: client wait %s after %.1fs (%d lookups)",
        runner_id,
        session_id,
        outcome,
        waited_s,
        attempts,
        extra=debug_event(
            "runner_client_wait",
            session_id=session_id,
            runner_id=runner_id,
            outcome=outcome,
            attempts=attempts,
            waited_s=round(waited_s, 3),
            timeout_s=timeout_s,
        ),
    )
    return client


async def _await_runner_connect(
    tunnel_registry: TunnelRegistry,
    runner_id: str,
    *,
    timeout_s: float,
    runner_exit_reports: RunnerExitReports | None,
) -> RunnerSession | None:
    """
    Wait for a runner's tunnel to register, ending early on a crash report.

    :param tunnel_registry: The server's ``TunnelRegistry``.
    :param runner_id: Runner id expected to connect, e.g.
        ``"runner_0123456789abcdef"``.
    :param timeout_s: Maximum seconds to wait, e.g. ``30.0``.
    :param runner_exit_reports: Crash-report store, or ``None`` to wait out
        ``timeout_s`` regardless.
    :returns: The connected runner's registry session, or ``None`` on
        timeout or when the runner was reported dead.
    """
    if runner_exit_reports is None:
        return await tunnel_registry.wait_for_runner(runner_id, timeout_s=timeout_s)
    # Race the event-driven connect signal against the crash-report poll;
    # whichever resolves first wins. A report means the runner is busted —
    # stop waiting and let the caller fail the turn now.
    connect_task = asyncio.ensure_future(
        tunnel_registry.wait_for_runner(runner_id, timeout_s=timeout_s)
    )
    try:
        while not connect_task.done():
            if runner_exit_reports.get(runner_id) is not None:
                return None
            await asyncio.wait({connect_task}, timeout=_RUNNER_CONVICTION_POLL_S)
    finally:
        if not connect_task.done():
            connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect_task
    return connect_task.result()


async def _resolve_connected_runner_client(
    session_id: str,
    runner_router: RunnerRouter | None,
    *,
    runner_id: str,
    deadline: float,
    runner_exit_reports: RunnerExitReports | None,
) -> tuple[httpx.AsyncClient | None, int]:
    """
    Resolve the client of a runner whose tunnel has connected, retrying a miss.

    Tries up to ``_RUNNER_CLIENT_RESOLVE_ATTEMPTS`` lookups,
    ``_RUNNER_CLIENT_RESOLVE_RETRY_S`` apart. Each pause is clamped to the time
    left before ``deadline``, and no further lookup starts once the deadline
    has passed or the daemon has reported the runner dead.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_router: The ``RunnerRouter`` instance, or ``None``.
    :param runner_id: The runner that connected, e.g. ``"runner_0123456789abcdef"``.
    :param deadline: ``time.monotonic()`` cutoff for starting lookups and
        accepting their results.
    :param runner_exit_reports: Crash-report store, or ``None``.
    :returns: ``(client, attempts)``; ``client`` is ``None`` when every lookup
        missed, and ``attempts`` counts the lookups made.
    """
    from omnigent.server.routes import sessions as _facade

    attempts = 0
    while True:
        if time.monotonic() >= deadline or (
            runner_exit_reports is not None and runner_exit_reports.get(runner_id) is not None
        ):
            return None, attempts
        attempts += 1
        client = await _get_runner_client(session_id, runner_router)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (
            runner_exit_reports is not None and runner_exit_reports.get(runner_id) is not None
        ):
            return None, attempts
        if client is not None or attempts >= _facade._RUNNER_CLIENT_RESOLVE_ATTEMPTS:
            return client, attempts
        await asyncio.sleep(min(_facade._RUNNER_CLIENT_RESOLVE_RETRY_S, remaining))


async def _validate_session_workspace(
    *,
    user_id: str | None,
    host_id: str,
    workspace: str | None,
    agent: Any,
    agent_cache: AgentCache | None,
    request: Request,
) -> str:
    """
    Validate a session's workspace against the agent's os_env boundary.

    Wraps the seven-step validation in
    :mod:`omnigent.server.routes._workspace_validation` and
    raises :class:`OmnigentError` on failure so the route layer
    converts the error into a 400 response with a clear message.
    See ``designs/SESSION_WORKSPACE_SELECTION.md`` for the full
    semantic spec.

    The caller's host ownership is checked BEFORE the ``host.stat``
    round-trip the validation performs, so a non-owner never reaches
    another user's host (raises 403/404 via ``resolve_host_owner``).

    :param user_id: Authenticated caller, e.g.
        ``"alice@example.com"``, or ``None`` when auth is disabled.
    :param host_id: Stable host id, e.g. ``"host_a1b2c3d4..."``.
    :param workspace: Absolute path supplied by the caller, e.g.
        ``"/Users/corey/universe/src/foo"``. ``None`` is rejected
        with the "workspace required when host_id is set" message.
    :param agent: The agent the session binds to. Used to load the
        bundle and read ``os_env.cwd`` for boundary computation.
    :param agent_cache: Cache for loading parsed agent specs from
        bundle storage. Required because session-create needs the
        spec; ``None`` is treated as a server config error.
    :param request: FastAPI request; ``request.app.state``
        carries the host registry and host store.
    :returns: The canonicalized workspace path that should be
        stored on the session row, e.g.
        ``"/Users/corey/universe/src/foo"`` (realpath; symlinks
        already resolved by the host).
    :raises OmnigentError: With ``ErrorCode.INVALID_INPUT`` on
        any validation failure (offline host, missing path,
        outside boundary, missing subdir). With
        ``ErrorCode.INTERNAL_ERROR`` if ``agent_cache`` is unset.
    """
    return await validate_existing_host_workspace(
        user_id=user_id,
        host_id=host_id,
        workspace=workspace,
        agent=agent,
        agent_cache=agent_cache,
        host_store=getattr(request.app.state, "host_store", None),
        host_registry=getattr(request.app.state, "host_registry", None),
    )


@dataclass
class _HostLaunchAttempt:
    """
    Outcome of a relaunch ``host.launch_runner`` round-trip.

    :param runner_id: The token-bound runner id minted for this attempt,
        e.g. ``"runner_token_abc123..."``. Always set (the binding is
        rotated before the frame is sent), even when the host refused.
    :param error_code: Structured failure category from the host's result
        frame, e.g. ``"harness_not_configured"``; ``None`` on a successful
        launch, on a timeout waiting for the result, or when the host sent
        no code.
    :param error: Human-readable failure message from the host, e.g.
        ``"harness 'codex' is not configured on host 'laptop' — run
        `omnigent setup` ..."``; ``None`` when there was no error.
    :param acknowledged: Whether the host confirmed ``status="launched"``;
        timeout and lost-connection attempts remain unconfirmed.
    """

    runner_id: str
    error_code: str | None = None
    error: str | None = None
    acknowledged: bool = False


async def _launch_runner_on_host(*args: Any, **kwargs: Any) -> _HostLaunchAttempt:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._launch_runner_on_host(*args, **kwargs)


# Per-conversation relaunch locks (single-flight; weak values so a lock is
# collected once no flight holds or awaits it), the most recent attempt per
# conversation (so a rider that short-circuits onto another flight's binding
# surfaces THAT flight's structured refusal instead of a generic connect
# timeout), and strong refs to the detached superseded-runner stops.
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_relaunch_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_relaunch_last_attempt: WorkspaceScopedCache[str, _HostLaunchAttempt] = WorkspaceScopedCache()
# Riders read the memo within a flight's own window (milliseconds), so it only
# has to outlive the racing callers, not the conversation. Cap it: a
# weak-valued map would drop entries the racers still need, and an uncapped one
# would keep a row for every conversation this process ever relaunched.
_RELAUNCH_MEMO_MAX = 512
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_detached_supersede_stops: set[asyncio.Task[None]] = set()
# Managed launches parked on a session's runner, woken when a relaunch rebinds it.
_runner_rebind_waiters: WorkspaceScopedCache[str, set[asyncio.Event]] = WorkspaceScopedCache()


def _notify_runner_rebound(session_id: str) -> None:
    """Wake the managed launches waiting on the runner *session_id* was bound to.

    :param session_id: Session whose runner binding a relaunch just replaced.
    """
    for rebound in _runner_rebind_waiters.get(session_id) or ():
        rebound.set()


@contextlib.contextmanager
def _runner_rebind_signal(session_id: str) -> Iterator[asyncio.Event]:
    """Yield an event set whenever a relaunch on this replica rebinds *session_id*.

    :param session_id: Session whose runner binding to watch.
    """
    rebound = asyncio.Event()
    waiters = _runner_rebind_waiters.get(session_id)
    if waiters is None:
        waiters = set()
        _runner_rebind_waiters[session_id] = waiters
    waiters.add(rebound)
    try:
        yield rebound
    finally:
        waiters.discard(rebound)
        if not waiters and _runner_rebind_waiters.get(session_id) is waiters:
            _runner_rebind_waiters.pop(session_id, None)


# Ancestor rows read per ownership check; deeper chains leave the runner up.
_OWNERSHIP_ANCESTOR_LOOKUP_LIMIT = 16


async def _owns_host_runner(conv: Conversation, conversation_store: ConversationStore) -> bool:
    """
    Whether ``conv`` owns the host runner it is bound to.

    A sub-agent created with ``parent_session_id`` keeps its ``host_id`` but
    inherits its parent's ``runner_id`` (a stale binding is healed back to the
    nearest live ancestor's), so it rides a runner an ancestor owns, and
    stopping that runner would take the parent and every sibling down. A
    sub-agent owns its runner only when a bounded walk reads every ancestor row
    and none is bound to the same runner or left unbound on the same host; an
    unverifiable chain fails closed.

    :param conv: Session row whose ``host_id``/``runner_id`` binding is being
        torn down.
    :param conversation_store: Store used to read the ancestor rows.
    :returns: ``True`` when stopping the runner on this session's behalf is safe.
    """
    if not conv.host_id or not conv.runner_id:
        return False
    visited = {conv.id}
    ancestor_id = conv.parent_conversation_id
    for _ in range(_OWNERSHIP_ANCESTOR_LOOKUP_LIMIT):
        if ancestor_id is None:
            return True
        if ancestor_id in visited:
            break
        visited.add(ancestor_id)
        try:
            ancestor = await asyncio.to_thread(conversation_store.get_conversation, ancestor_id)
        except Exception:  # noqa: BLE001
            _logger.warning(
                "Runner ownership check for %s could not read ancestor %s; leaving the runner up",
                conv.id,
                ancestor_id,
                exc_info=True,
                extra={"session_id": conv.id},
            )
            return False
        # A missing or unbound ancestor row could hide the owner, so leave the runner up.
        if (
            ancestor is None
            or ancestor.runner_id == conv.runner_id
            or (ancestor.runner_id is None and ancestor.host_id == conv.host_id)
        ):
            return False
        ancestor_id = ancestor.parent_conversation_id
    if ancestor_id is None:
        return True
    _logger.warning(
        "Runner ownership check for %s stopped at ancestor %s (cycle or more than %d "
        "ancestors); leaving the runner up",
        conv.id,
        ancestor_id,
        _OWNERSHIP_ANCESTOR_LOOKUP_LIMIT,
        extra={"session_id": conv.id},
    )
    return False


def _spawn_superseded_runner_stop(
    session_id: str,
    host_id: str,
    runner_id: str,
    host_registry: HostRegistry,
) -> None:
    """
    Stop a relaunch's superseded runner as a retained background task.

    The relaunch has already rotated the session's binding, so the old
    runner serves nothing — but left alive it idles forever (tunnel still
    authenticating, transcript forwarder still tailing the session): one
    leaked generation per relaunch, each holding a native pane. Detached so
    the relaunch's latency never waits out the stop's ack timeout; the host
    connection is live by construction here (the launch frame just went
    over it), so delivery is the overwhelmingly common case, and the
    host-side supersession check covers a lost frame. Any failure is
    logged rather than left as an unretrieved task exception.

    :param session_id: Session/conversation identifier.
    :param host_id: The session's owning host.
    :param runner_id: The superseded runner's id.
    :param host_registry: Registry holding the live host tunnel.
    """

    async def _stop_and_log() -> None:
        try:
            await _stop_session_host_runner(
                session_id,
                host_id,
                runner_id,
                host_registry,
                expect_already_stopped=True,
            )
        except Exception:  # noqa: BLE001 — must never die unobserved
            _logger.warning(
                "Superseded-runner stop failed for session %s runner %s; "
                "the host-side supersession check reaps it on the next relaunch",
                session_id,
                runner_id,
                exc_info=True,
                extra={"session_id": session_id},
            )

    task = asyncio.create_task(_stop_and_log())
    _detached_supersede_stops.add(task)
    task.add_done_callback(_detached_supersede_stops.discard)


#: Code of the info-level transcript notice left when a relaunch found the
#: session workspace deleted and the host recreated it empty.
_WORKSPACE_RECREATED_NOTICE_CODE = "workspace_recreated"


async def _note_workspace_recreated_on_host(
    conv: Conversation,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist and publish the notice that the host recreated the session workspace.

    Runs once per launch, under the relaunch lock, so riders of the same
    flight never duplicate it. A persistence failure is logged, not raised:
    the runner is already starting and the turn should proceed.

    :param conv: The relaunched session row (supplies ``workspace``).
    :param conversation_store: Store used for the durable append.
    """
    item = NewConversationItem(
        type="error",
        response_id=generate_task_id(),
        data=ErrorData(
            source="execution",
            code=_WORKSPACE_RECREATED_NOTICE_CODE,
            message=(
                f"The session workspace {conv.workspace} no longer existed on the "
                "host, so it was recreated as an empty directory. Anything it used "
                "to contain is gone; restore the checkout or worktree if the agent "
                "needs it."
            ),
            level="info",
        ),
    )
    try:
        persisted = await asyncio.to_thread(conversation_store.append, conv.id, [item])
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to persist workspace-recreated notice for session %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return
    if persisted:
        _publish_external_conversation_item(conv.id, persisted[0])


async def _launch_runner_on_host_impl(
    conv: Conversation,
    conversation_store: ConversationStore,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    *,
    replace_move_claim: bool = False,
    recovery: SessionRecovery | None = None,
    recovery_allowed: Callable[[], bool] | None = None,
) -> _HostLaunchAttempt:
    """
    Ask a host to spawn a runner for a session and capture the result.

    Generates a new binding token, writes the runner_id to the session
    row, sends ``host.launch_runner`` (carrying the session's canonical
    harness so the host can refuse an unconfigured one), and waits up to
    :data:`_HOST_LAUNCH_RESULT_TIMEOUT_S` for the host's result frame.
    Does NOT wait for the runner to *connect* — the caller polls for that
    separately; this only captures the spawn/refuse verdict so a
    structured refusal (harness not configured) can be surfaced instead
    of silently timing out as ``RUNNER_UNAVAILABLE``.

    Single-flight per conversation: concurrent callers (a turn POST racing a
    terminal ensure, both seeing the runner offline) serialize on a
    per-conversation lock, and a caller that waited re-reads the row — a
    binding another flight just rotated is ridden instead of spawning a
    second runner. The superseded runner is stopped best-effort in the
    background (see :func:`_spawn_superseded_runner_stop`); before this,
    every relaunch leaked the previous runner process on the host.

    :param conv: The conversation that needs a runner.
    :param conversation_store: Store for updating ``runner_id``.
    :param host_registry: In-memory ``HostRegistry``.
    :param host_conn: The live ``HostConnection`` for the host.
    :param replace_move_claim: Whether this launch may replace a move's claim
        on the runner; only the move's own sandbox launch may.
    :returns: The :class:`_HostLaunchAttempt` — the new runner id plus any
        structured refusal from the host.
    """
    lock = _relaunch_locks.setdefault(conv.id, asyncio.Lock())
    previous_attempt = _relaunch_last_attempt.get(conv.id)
    async with lock:
        # Re-read under the lock: a binding that moved past the caller's
        # snapshot means another flight just relaunched (concurrently, or
        # a moment ago) — ride its runner rather than rotating it away
        # and double-spawning. Return that flight's own attempt when it is
        # on record, so a structured refusal (harness not configured,
        # workspace missing) still reaches this caller's error surface.
        fresh = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
        if fresh is None:
            # Deleted mid-relaunch: don't rotate a vanished row or spawn a
            # runner for a session nothing can route to.
            return _HostLaunchAttempt(
                runner_id=conv.runner_id or "",
                error_code="session_not_found",
                error="session was deleted while its relaunch was in flight",
            )
        from omnigent.server.managed_hosts import is_move_claim

        if is_move_claim(fresh.runner_id) and not replace_move_claim:
            # A move holds the session, perhaps claimed since the caller's read:
            # there's no runner to ride, and its sandbox's launch starts one.
            # Not recorded as a launch, so the move's own launch, which may be
            # waiting on this lock, doesn't take it for its result.
            return _move_in_progress_attempt(fresh.runner_id or "")
        last = _relaunch_last_attempt.get(conv.id)
        # Recovery can rotate the binding without launching it. Ordinary input
        # needs its own admission after that recovery is cancelled.
        retry_cancelled_recovery = (
            recovery is None
            and last is not None
            and last.runner_id == fresh.runner_id
            and last.error_code == "recovery_cancelled"
        )
        # A waiter may already have read the active flight's replacement binding.
        if (
            not retry_cancelled_recovery
            and last is not None
            and last is not previous_attempt
            and last.runner_id == fresh.runner_id
        ):
            return last
        if not retry_cancelled_recovery and fresh.runner_id and fresh.runner_id != conv.runner_id:
            if last is not None and last.runner_id == fresh.runner_id:
                return last
            return _HostLaunchAttempt(runner_id=fresh.runner_id)
        attempt = await _launch_runner_on_host_locked(
            fresh,
            conversation_store,
            host_registry,
            host_conn,
            replace_move_claim=replace_move_claim,
            recovery=recovery,
            recovery_allowed=recovery_allowed,
        )
        # Re-insert so the plain dict's insertion order is newest-last, then
        # evict from the front once past the cap.
        _relaunch_last_attempt.pop(conv.id, None)
        _relaunch_last_attempt[conv.id] = attempt
        while len(_relaunch_last_attempt) > _RELAUNCH_MEMO_MAX:
            del _relaunch_last_attempt[next(iter(_relaunch_last_attempt))]
        return attempt


def _move_in_progress_attempt(claim: str) -> _HostLaunchAttempt:
    """
    The refusal for a launch that finds a move's claim on the session.

    :param claim: The move's claim, e.g. ``"runner_token_move_…"``; callers
        recognize the refusal by it (:func:`~omnigent.server.managed_hosts.is_move_claim`).
    """
    return _HostLaunchAttempt(
        runner_id=claim,
        error_code="session_binding_changed",
        error="the session is moving to a new sandbox",
    )


# The user fixes these on their own host (set up the harness, restore the
# workspace) and the launch path already tells them how, so they are not server
# errors.
_USER_FIXABLE_REFUSAL_CATEGORIES = frozenset({ErrorCategory.USER, ErrorCategory.CONFIG})


def _log_host_launch_refusal(refusal_code: object) -> None:
    """
    Log a host's refusal to launch a runner.

    :param refusal_code: The ``error_code`` from the host's failed launch result.
    """
    # Unmapped codes (spawn failures) are attributed on the host's own row.
    refusal_category: ErrorCategory | None = None
    if isinstance(refusal_code, str):
        mapped = category_for_code(refusal_code)
        if mapped is not ErrorCategory.UNKNOWN:
            refusal_category = mapped
    log = (
        _logger.warning if refusal_category in _USER_FIXABLE_REFUSAL_CATEGORIES else _logger.error
    )
    log(
        "Host refused runner launch",
        extra=debug_event(
            "runner_launch_failed",
            stage="runner_launch",
            error_code=refusal_code,
            error_category=refusal_category.value if refusal_category else None,
            error_impact=ErrorImpact.BLOCKING.value,
            error_phase=ErrorPhase.RUNNER_LAUNCH.value,
        ),
    )


async def _launch_runner_on_host_locked(
    conv: Conversation,
    conversation_store: ConversationStore,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    *,
    replace_move_claim: bool = False,
    recovery: SessionRecovery | None = None,
    recovery_allowed: Callable[[], bool] | None = None,
) -> _HostLaunchAttempt:
    """The launch round-trip proper; runs under the conversation's lock."""
    from dataclasses import replace

    from omnigent.host.frames import HostLaunchRunnerFrame, encode_host_frame
    from omnigent.runner.identity import token_bound_runner_id
    from omnigent.scheduled_context import current_scheduled_run
    from omnigent.server.managed_hosts import is_move_claim

    if is_move_claim(conv.runner_id) and not replace_move_claim:
        # The session is moving onto a new sandbox; that launch starts its runner.
        return _move_in_progress_attempt(conv.runner_id or "")
    await host_registry.admit_launch(host_conn, conv.id)
    if recovery is not None and (
        recovery_allowed is None
        or not await asyncio.to_thread(recovery_allowed)
        or await asyncio.to_thread(conversation_store.get_session_recovery, conv.id) != recovery
    ):
        return _HostLaunchAttempt(
            runner_id=conv.runner_id or "",
            error_code="recovery_cancelled",
            error="Recovery was superseded before runner launch",
        )
    superseded_runner_id = conv.runner_id
    reap_superseded = await _owns_host_runner(conv, conversation_store)
    binding_token = secrets.token_urlsafe(32)
    new_runner_id = token_bound_runner_id(binding_token)

    if recovery is not None:
        launching = replace(recovery, launch_runner_id=new_runner_id)
        if not await asyncio.to_thread(
            conversation_store.replace_session_recovery, conv.id, recovery, launching
        ):
            return _HostLaunchAttempt(
                runner_id=conv.runner_id or "",
                error_code="recovery_cancelled",
                error="Recovery was superseded before runner launch",
            )
        recovery = launching
    try:
        # Only while the runner is still the one this launch read, so a claim a
        # move took meanwhile isn't overwritten. The host may have changed: an
        # admitted launch still goes ahead after its host is revoked.
        bound_conv = await asyncio.to_thread(
            conversation_store.replace_runner_id,
            conv.id,
            new_runner_id,
            expected_runner=conv,
        )
    except ValueError:
        return _HostLaunchAttempt(
            runner_id=conv.runner_id or "",
            error_code="session_binding_changed",
            error="the session's host or runner changed before the runner could start",
        )
    _notify_runner_rebound(conv.id)
    if recovery:
        rebound_recovery = replace(recovery, runner_id=new_runner_id)
        if not await asyncio.to_thread(
            conversation_store.replace_session_recovery,
            conv.id,
            recovery,
            rebound_recovery,
        ):
            return _HostLaunchAttempt(
                runner_id=new_runner_id,
                error_code="recovery_cancelled",
                error="Recovery was superseded before runner launch",
            )
        recovery = rebound_recovery
    if bound_conv.runner_last_seen is not None:
        # The new token has not reached the host, so this stamp can only
        # belong to the previous runner. Clear it before launching.
        await asyncio.to_thread(conversation_store.clear_runner_liveness, new_runner_id)
    _logger.info(
        "Session bound to runner",
        extra=debug_event(
            "session_runner_bound",
            session_id=conv.id,
            runner_id=new_runner_id,
            operation="replace" if superseded_runner_id else "launch",
            stage="runner_launch",
        ),
    )
    with runner_log_scope(conv.id, new_runner_id):
        if reap_superseded and superseded_runner_id and conv.host_id is not None:
            # The old runner is unbound as of the replace above; reap it so it
            # doesn't idle on the host. A sub-agent's inherited runner stays up
            # for the ancestor that owns it.
            _spawn_superseded_runner_stop(
                conv.id, conv.host_id, superseded_runner_id, host_registry
            )

        # Pull workspace from the session row — populated and validated
        # at session create per designs/SESSION_WORKSPACE_SELECTION.md.
        # The check constraint guarantees workspace is non-NULL when
        # host_id is set, so this assertion is a tripwire for any path
        # that bypassed the validation.
        if conv.workspace is None:  # pragma: no cover — constraint guards
            _logger.error(
                "session %s has host_id=%s but workspace is NULL — schema "
                "constraint should have prevented this",
                conv.id,
                conv.host_id,
                extra=debug_event(
                    "runner_launch_failed",
                    session_id=conv.id,
                    stage="runner_launch",
                    error_code="host_launch_failed",
                ),
            )
            return _HostLaunchAttempt(runner_id=new_runner_id)
        request_id = secrets.token_hex(8)
        # Canonical harness for the host's create-time configuration check, read from
        # the agent store in a worker. None (agent not resolvable) skips the host-side
        # check — fail open.
        harness = await asyncio.to_thread(_resolve_harness, conv)
        launch_frame = encode_host_frame(
            HostLaunchRunnerFrame(
                request_id=request_id,
                binding_token=binding_token,
                scheduled_run=current_scheduled_run(),
                workspace=conv.workspace,
                session_id=conv.id,
                harness=harness,
                mcp_disabled_servers_active_harnesses=host_registry.mcp_disabled_servers_active_harnesses(),
                inference_config=(
                    conv.inference_snapshot["runtime_config"] if conv.inference_snapshot else None
                ),
                # Only the binding we just replaced: an unbound session's old
                # runner may now serve its /clear or /switch successor.
                superseded_runner_ids=(superseded_runner_id,) if superseded_runner_id else (),
                recovery=recovery is not None,
            )
        )
        if recovery is not None and (
            recovery_allowed is None
            or not await asyncio.to_thread(recovery_allowed)
            or await asyncio.to_thread(conversation_store.get_session_recovery, conv.id)
            != recovery
        ):
            return _HostLaunchAttempt(
                runner_id=new_runner_id,
                error_code="recovery_cancelled",
                error="Recovery was superseded before runner launch",
            )
        for enqueue_attempt in range(2):
            launch_future: asyncio.Future[HostLaunchResult] = (
                asyncio.get_running_loop().create_future()
            )
            host_conn.pending_launches[request_id] = launch_future
            try:
                host_registry.send_text(host_conn, launch_frame)
            except ConnectionError:
                host_conn.pending_launches.pop(request_id, None)
                launch_future.cancel()
                replacement = host_registry.get(host_conn.host_id)
                # A replacement must request recovery under its own capability and policy.
                if (
                    recovery is None
                    and enqueue_attempt == 0
                    and replacement is not None
                    and replacement is not host_conn
                ):
                    # send_text rejected before enqueue; reuse this binding and frame once.
                    await host_registry.admit_launch(replacement, conv.id)
                    host_conn = replacement
                    continue
                _logger.warning(
                    "Host %s connection lost while launching runner for %s",
                    conv.host_id,
                    conv.id,
                    extra=debug_event(
                        "runner_launch_failed",
                        session_id=conv.id,
                        stage="runner_launch",
                        error_code="host_launch_failed",
                        enqueue_attempt=enqueue_attempt + 1,
                    ),
                )
                return _HostLaunchAttempt(runner_id=new_runner_id)
            break
        try:
            result = await asyncio.wait_for(
                launch_future,
                timeout=_HOST_LAUNCH_RESULT_TIMEOUT_S,
            )
        except TimeoutError:
            # No result yet — fall through to the caller's connect wait, which
            # preserves the prior fire-and-forget timing for a slow-but-fine host.
            # A slow host, not a refusal: the launch may still land.
            _logger.warning(
                "Host launch acknowledgement timed out",
                extra=debug_event(
                    "runner_launch_failed",
                    stage="runner_launch",
                    error_code="host_launch_timeout",
                    error_category=ErrorCategory.HOST.value,
                    error_impact=ErrorImpact.TRANSIENT.value,
                    error_phase=ErrorPhase.RUNNER_LAUNCH.value,
                ),
            )
            return _HostLaunchAttempt(runner_id=new_runner_id)
        finally:
            host_conn.pending_launches.pop(request_id, None)
            if not launch_future.done():
                launch_future.cancel()
        if result.get("status") == "failed":
            _log_host_launch_refusal(result.get("error_code"))
            return _HostLaunchAttempt(
                runner_id=new_runner_id,
                error_code=result.get("error_code"),
                error=result.get("error"),
            )
        if result.get("workspace_recreated"):
            _logger.warning(
                "Host recreated the missing workspace for session %s",
                conv.id,
                extra=debug_event(
                    "workspace_recreated",
                    session_id=conv.id,
                    runner_id=new_runner_id,
                    stage="runner_launch",
                    workspace=conv.workspace,
                ),
            )
            await _note_workspace_recreated_on_host(conv, conversation_store)
        return _HostLaunchAttempt(runner_id=new_runner_id, acknowledged=True)


class _ManagedLaunchSuperseded(Exception):
    """The session was rebound or its launch withdrawn during provisioning."""


def _role_launch_withdrawn(conv: Conversation) -> bool:
    """A role restart withdrew this launch under the binding lock."""
    return (
        conv.archived
        and PROJECT_IDENTITY_LABEL_KEY in conv.labels
        and conv.labels.get(ROLE_LAUNCH_WITHDRAWN_LABEL_KEY) == "1"
    )


def _persist_managed_binding(
    session_id: str,
    managed: ManagedHostLaunch,
    conversation_store: ConversationStore,
    *,
    sandbox_profiles: Any,
    sandbox_profile: dict[str, Any] | None = None,
    relaunch_host: Host | None = None,
    held_runner_id: str | None = None,
    reused_session: Conversation | None = None,
) -> Conversation:
    """Bind and check withdrawal on the resulting row, including during shutdown."""
    if reused_session is not None:
        from dataclasses import replace

        bound = conversation_store.get_conversation(session_id, label_keys=())
        if bound is None:
            raise ConversationNotFoundError(f"conversation {session_id!r} does not exist")
        if bound.host_id != managed.host_id:
            raise _ManagedLaunchSuperseded
        conv = replace(
            reused_session,
            host_id=bound.host_id,
            workspace=bound.workspace,
            git_branch=bound.git_branch,
            runner_id=bound.runner_id,
            runner_last_seen=bound.runner_last_seen,
        )
        return _drop_claude_launch_args_from_another_host(conversation_store, conv)

    snapshot = sandbox_profile or (
        sandbox_profiles.get_session_snapshot(session_id) if sandbox_profiles is not None else None
    )
    if snapshot is None and held_runner_id is not None:
        try:
            conv = conversation_store.set_host_id(
                session_id,
                managed.host_id,
                managed.workspace,
                expected_runner_id=held_runner_id,
            )
        except ValueError as exc:
            raise _ManagedLaunchSuperseded from exc
    elif snapshot is None:
        conv = conversation_store.set_host_id(session_id, managed.host_id, managed.workspace)
    else:
        try:
            conversation_store.bind_profiled_host(
                session_id,
                managed.host_id,
                managed.workspace,
                snapshot,
                expected_runner_id=held_runner_id,
            )
        except ValueError as exc:
            if held_runner_id is None:
                raise
            raise _ManagedLaunchSuperseded from exc
        conv = conversation_store.get_conversation(session_id)
        if conv is None:
            raise ConversationNotFoundError(f"conversation {session_id!r} does not exist")
    if relaunch_host is None and held_runner_id is None and _role_launch_withdrawn(conv):
        raise _ManagedLaunchSuperseded
    return _drop_claude_launch_args_from_another_host(conversation_store, conv)


async def _rollback_fresh_managed_host(
    session_id: str,
    managed: ManagedHostLaunch,
    conversation_store: ConversationStore,
    host_store: HostStore,
    sandbox_config: ManagedSandboxDeployment,
    *,
    clear_profile: bool,
) -> None:
    """Release this launch's binding and sandbox without touching a newer generation."""
    from omnigent.server.managed_hosts import terminate_managed_host

    with contextlib.suppress(ConversationNotFoundError):
        await asyncio.to_thread(
            conversation_store.clear_host_binding,
            session_id,
            expected_host_id=managed.host_id,
            expected_sandbox_id=managed.sandbox_id,
            clear_profile=clear_profile,
            return_conversation=False,
        )
    host = await asyncio.to_thread(host_store.get_host, managed.host_id)
    if host is not None and (
        managed.sandbox_id is None
        or (
            host.sandbox_id == managed.sandbox_id
            and host.sandbox_provider == managed.sandbox_provider
        )
    ):
        await terminate_managed_host(host, host_store, sandbox_config, keep_if_bound=True)


def _start_managed_launch_task(
    session_id: str,
    launch: Coroutine[Any, Any, None],
    *,
    conversation_store: ConversationStore,
    host_store: HostStore,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    startup: ManagedStartupInputs | None,
    held_runner_id: str | None = None,
    sandbox_profiles: Any = None,
) -> asyncio.Task[None]:
    """
    Run a managed launch in the background, failing saved inputs it can't deliver.

    The task is tracked so shutdown lets it bind its host before cancelling it;
    *launch* must run inside this task because the bind step untracks the
    current task.

    :param session_id: The session the launch provisions a sandbox for.
    :param launch: The :func:`_run_managed_launch` coroutine (or a wrapper
        that awaits it).
    :param conversation_store: Store holding the session row.
    :param host_store: Host registrations for a withdrawn shutdown handoff.
    :param sandbox_config: Deployment used to release a withdrawn sandbox.
    :param tracker: The app's launch tracker; a settled failure is read here.
    :param startup: The server's saved-input service, or ``None`` when the
        server has none.
    :param held_runner_id: The claim a move holds on the session's runner
        while this launch provisions, released if shutdown abandons it.
    :param sandbox_profiles: The server's sandbox-profile catalog. A session
        that shutdown hands to its started host is bound with its profile, as
        the launch's own bind does. ``None`` when profiles are off.
    :returns: The launch task.
    """
    # Read before the launch settles, which forgets a superseded entry.
    entry = tracker.get(session_id)
    if entry is not None:
        entry.move_claim = held_runner_id
    superseded_note = (
        "The message wasn't sent: the session's move to a new sandbox was cancelled "
        "before the sandbox was ready. Send it again."
        if held_runner_id is not None
        else "The message wasn't sent because the sandbox launch was cancelled. Send it again."
    )

    async def hold_to_settle(*, unbound_only: bool = False) -> str:
        """
        Hold the session under the move's claim while this launch settles it.

        Only the move releases its claim, so until it does nothing else can bind
        the session: a host that takes it afterwards isn't settled with this
        launch's outcome. A claim handed over to the sandbox's replica, or one
        its runner replaced, is taken back first, from the binding just read.

        :param unbound_only: Leave a session bound to this launch's sandbox to
            that sandbox's replica, which finishes the launch.
        :returns: ``"held"``; ``"bound"`` when left to the sandbox's replica; or
            ``"taken"`` when another host has the session.
        """
        if held_runner_id is None:
            return "held"
        for _ in range(3):
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is None or current.runner_id == held_runner_id:
                return "held"
            on_sandbox = (
                current.host_id is not None
                and entry is not None
                and entry.host_id == current.host_id
            )
            if not on_sandbox and (current.host_id is not None or current.runner_id is not None):
                return "taken"
            if on_sandbox and unbound_only:
                return "bound"
            try:
                await asyncio.to_thread(
                    conversation_store.replace_runner_id,
                    session_id,
                    held_runner_id,
                    expected_binding=current,
                )
            except ConversationNotFoundError:
                return "held"
            except ValueError:
                continue  # Changed since the read; classify it again.
            return "held"
        # Still contended after repeated reads: don't settle the session.
        return "taken"

    async def release_claim() -> None:
        """Drop the move's claim, keeping any host its sandbox bound."""
        if held_runner_id is None:
            return
        for _ in range(3):
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is None or current.runner_id != held_runner_id:
                return
            # Compare-and-clear on the exact binding read, so the host stays.
            try:
                await asyncio.to_thread(
                    conversation_store.clear_runner_id, session_id, expected_binding=current
                )
            except ConversationNotFoundError:
                return
            except ValueError:
                continue
            return

    async def settle_superseded() -> None:
        # Another host runs the session: nothing failed there, but what was
        # held for this sandbox will never reach it.
        tracker.finish(session_id)
        _publish_sandbox_status(session_id, "ready")
        if startup is not None:
            await startup.release_held_inputs(
                session_id, superseded_note, move_claim=held_runner_id
            )

    async def settle(held: str, record: Callable[[], Awaitable[object]] | None) -> None:
        """Record the launch's outcome while the session is held, then release the claim."""
        if held == "taken":
            await settle_superseded()
            return
        try:
            if held == "held" and record is not None:
                await record()
        finally:
            await release_claim()

    # Only a move's failure carries its claim; a create's launch has none.
    move_kwargs = {"move_claim": held_runner_id} if held_runner_id is not None else {}

    def record_failure(reason: str) -> Callable[[], Awaitable[object]] | None:
        if startup is None:
            return None
        return lambda: startup.record_launch_failure(session_id, reason, **move_kwargs)

    async def hand_off_to_sandbox_host(conv: Conversation) -> bool:
        """
        Return whether shutdown handed off or withdrew the started host.

        That host can still connect once this server is gone, and the replica it
        connects to starts the runner of a bound session whose startup is pending,
        so a launch only shutdown stopped needn't fail. A launch that already
        failed has torn its host down. A move keeps its own settlement: its claim
        and its earlier binding are the move's to settle.
        """
        if launch_task not in _shutdown_cancelled_managed_launch_tasks:
            return False
        if entry is None or entry.handoff_host is None or entry.error is not None:
            return False
        if held_runner_id is not None:
            return False
        managed = entry.handoff_host
        host_id = managed.host_id
        try:
            if conv.archived:
                if not _role_launch_withdrawn(conv):
                    return False
                raise _ManagedLaunchSuperseded
            await asyncio.to_thread(
                _persist_managed_binding,
                session_id,
                managed,
                conversation_store,
                sandbox_profiles=sandbox_profiles,
            )
        except _ManagedLaunchSuperseded:
            if not entry.superseded:
                await _rollback_fresh_managed_host(
                    session_id,
                    managed,
                    conversation_store,
                    host_store,
                    sandbox_config,
                    clear_profile=sandbox_profiles is not None,
                )
                entry.superseded = True
                tracker.finish(session_id)
            if startup is not None:
                await startup.release_held_inputs(session_id, superseded_note, move_claim=None)
            return True
        except Exception:  # noqa: BLE001 — failing the launch is still the fallback.
            _logger.warning(
                "Shutdown could not hand session %s's managed launch to host %s",
                session_id,
                host_id,
                exc_info=True,
            )
            return False
        entry.host_id = host_id
        entry.bound.set()
        _logger.info(
            "Shutdown handed session %s's managed launch to host %s; the replica the host "
            "connects to starts its runner",
            session_id,
            host_id,
        )
        return True

    async def record_unbound_launch_failure() -> None:
        # Shutdown gave up on the launch. Bound, the host's replica finishes
        # it. Unbound, a host the launch already started takes the session;
        # otherwise no replica can finish it, so fail the saved inputs rather
        # than leave them pending with nothing to deliver them.
        assert startup is not None
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is not None and conv.host_id is None:
            if await hand_off_to_sandbox_host(conv):
                return
            await startup.record_launch_failure(
                session_id,
                "the server shut down before the sandbox finished launching",
                **move_kwargs,
            )

    async def settle_cancelled() -> None:
        await settle(
            await hold_to_settle(unbound_only=True),
            record_unbound_launch_failure if startup is not None else None,
        )

    async def launch_and_record_failure() -> None:
        try:
            await launch
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    settle_cancelled(), timeout=_MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S
                )
            raise
        except Exception as exc:
            await settle(
                await hold_to_settle(),
                record_failure(f"managed sandbox failed to launch: {exc}"),
            )
            raise
        if entry is not None and entry.superseded:
            if startup is not None:
                await startup.release_held_inputs(
                    session_id, superseded_note, move_claim=held_runner_id
                )
            return
        failed = tracker.get(session_id)
        if failed is not None and failed.error is not None:
            await settle(await hold_to_settle(), record_failure(failed.error))

    launch_task = asyncio.create_task(launch_and_record_failure())
    if entry is not None and startup is not None:
        entry.settlement_pending = True

        def settlement_done(_task: asyncio.Task[None], attempt: ManagedLaunch = entry) -> None:
            attempt.settlement_pending = False

        launch_task.add_done_callback(settlement_done)
    _managed_launch_tasks.add(launch_task)
    _unbound_managed_launch_tasks.add(launch_task)
    launch_task.add_done_callback(_managed_launch_tasks.discard)
    launch_task.add_done_callback(_unbound_managed_launch_tasks.discard)
    return launch_task


async def cancel_managed_launch_tasks(drain_s: float = 0.0) -> None:
    """
    Let in-flight managed launches bind their host, then cancel them.

    Lifespan-teardown hook. A launch cancelled before it binds the session
    to its host strands the session: no other replica knows which host it
    belongs to, so its sandbox never serves it and its saved messages are
    never delivered. Once bound, whichever replica the host tunnels to
    starts the runner and delivers them, so only the bind is waited for.
    A launch still unbound after *drain_s* is cancelled: one whose host has
    already started binds the session to that host, and any other records
    itself failed. A role restart that withdrew the launch releases its sandbox
    instead of handing it off.

    :param drain_s: Longest wait for unbound launches, in seconds — the
        deployment's :attr:`ManagedSandboxDeployment.shutdown_drain_s`.
    :returns: None once launches settle or the cancellation wait expires.
        The launch registry keeps unfinished tasks alive until they complete.
    """
    if not _managed_launch_tasks:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + drain_s
    if _unbound_managed_launch_tasks and drain_s > 0:
        _logger.info(
            "Waiting up to %gs for %d managed launch(es) to bind their host before shutdown",
            drain_s,
            len(_unbound_managed_launch_tasks),
        )
    while _unbound_managed_launch_tasks and loop.time() < deadline:
        await asyncio.sleep(0.2)
    if _unbound_managed_launch_tasks:
        _logger.warning(
            "Cancelling %d managed launch(es) still unbound after %gs",
            len(_unbound_managed_launch_tasks),
            drain_s,
        )

    def launch_done(task: asyncio.Task[None]) -> None:
        _shutdown_cancelled_managed_launch_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # Consume failures even if the launch outlives shutdown.

    tasks = list(_managed_launch_tasks)
    if not tasks:
        return
    for task in tasks:
        _shutdown_cancelled_managed_launch_tasks.add(task)
        task.add_done_callback(launch_done)
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=_MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S)
    if pending:
        _logger.warning(
            "%d managed launch task(s) still running %gs after shutdown cancellation",
            len(pending),
            _MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S,
        )


# The longest launcher refusal a session's sandbox status shows.
_LAUNCH_REASON_LIMIT = 500


async def _provision_managed_sandbox(
    *,
    session_id: str,
    owner: str,
    sandbox_config: ManagedSandboxDeployment,
    repos: Sequence[RepoWorkspace],
    tracker: ManagedLaunchTracker,
    host_store: HostStore,
    relaunch_host: Host | None,
    provider: str | None = None,
    agent_name: str | None = None,
    host_id: str | None = None,
    relaunch_slice_key_enabled: bool = False,
) -> ManagedHostLaunch | None:
    """
    Run the provision phase of a background managed launch.

    Dispatches to :func:`relaunch_managed_host` (existing host row)
    or :func:`launch_managed_host` (fresh identity) and converts any
    failure into a settled tracker entry — the background task has no
    caller to raise to.

    :param session_id: Session/conversation identifier.
    :param owner: User the managed host acts for.
    :param sandbox_config: The deployment's sandbox config.
    :param repos: Repository workspaces to clone (empty for none).
    :param tracker: The app's launch tracker (failed here on error).
    :param host_store: Persistent host registrations.
    :param relaunch_host: Existing host row for a relaunch, or
        ``None`` for a first launch.
    :param provider: Requested sandbox provider for a first launch, or
        ``None`` for the default. Ignored on a relaunch, which stays on
        the host row's recorded provider.
    :param agent_name: Server-resolved built-in agent name the session
        runs, stamped as the runner Pod's ``omnigent.ai/agent`` classifier
        (Kubernetes only), or ``None`` to leave it unstamped.
    :param host_id: Host id a managed create asked for, or
        ``None`` to mint one. Ignored on a relaunch, which keeps the host's
        identity.
    :param relaunch_slice_key_enabled: On a relaunch, whether the host routes
        by its own id, as at its first launch.
    :returns: The launch result, or ``None`` when the launch failed
        (the tracker entry is already settled with the reason).
    """
    from omnigent.server.managed_hosts import launch_managed_host, relaunch_managed_host

    def _on_stage(stage: str, details: str | None = None) -> None:
        """
        Relay a launch-pipeline stage to the session's progress surface.

        Passed into the launch helpers, which may invoke it from the
        worker thread their sandbox exec steps run on —
        :func:`_publish_sandbox_status` is thread-safe.

        :param stage: The stage just entered, e.g. ``"cloning"``.
        :param details: What the user needs to do, for ``"action_required"``.
        """
        _publish_sandbox_status(session_id, stage, details=details)

    try:
        if relaunch_host is not None:
            return await relaunch_managed_host(
                config=sandbox_config,
                host=relaunch_host,
                host_store=host_store,
                repos=repos,
                agent_name=agent_name,
                on_stage=_on_stage,
                slice_key_enabled=relaunch_slice_key_enabled,
                launch_state=tracker.get(session_id),
            )
        return await launch_managed_host(
            config=sandbox_config,
            owner=owner,
            host_store=host_store,
            repos=repos,
            provider=provider,
            agent_name=agent_name,
            on_stage=_on_stage,
            host_id=host_id,
            launch_state=tracker.get(session_id),
        )
    except HTTPException as exc:
        _logger.warning(
            "Managed sandbox launch failed for session %s: %s",
            session_id,
            exc.detail,
            extra={"session_id": session_id},
        )
        tracker.fail(session_id, str(exc.detail))
        _publish_sandbox_status(session_id, "failed", str(exc.detail))
        return None
    except click.ClickException as exc:
        # A launcher's own refusal outside the guarded provision step names its reason too.
        # Only the first part is shown, so only that much is cleaned.
        shown = exc.message[:_LAUNCH_REASON_LIMIT]
        reason = " ".join("".join(c if c.isprintable() else " " for c in shown).split())
        detail = f"managed sandbox launch failed: {reason}"[:_LAUNCH_REASON_LIMIT]
        _logger.warning(
            "Managed sandbox launch failed for session %s: %s",
            session_id,
            detail,
            extra={"session_id": session_id},
        )
        tracker.fail(session_id, detail)
        _publish_sandbox_status(session_id, "failed", detail)
        return None
    except Exception:  # noqa: BLE001
        # Broad on purpose: this is a fire-and-forget task — an
        # unexpected error must settle the tracker (or a waiting
        # message POST hangs until its timeout) and must not escape
        # as an unhandled-task traceback.
        _logger.exception(
            "Managed sandbox launch crashed for session %s",
            session_id,
            extra={"session_id": session_id},
        )
        tracker.fail(session_id, "internal error during managed sandbox launch")
        _publish_sandbox_status(
            session_id, "failed", "internal error during managed sandbox launch"
        )
        return None


async def _wait_for_managed_runner_tunnel(
    session_id: str,
    runner_id: str,
    tunnel_registry: TunnelRegistry,
    tracker: ManagedLaunchTracker,
    *,
    settle_failure: bool = True,
    conversation_store: ConversationStore | None = None,
    host_id: str | None = None,
    acknowledged: bool = False,
) -> bool:
    """
    Wait for a launched managed runner to connect, failing the launch on timeout.

    A message that finds the runner slow to connect relaunches it on the same
    host, and the host stops the runner it replaced. Given *conversation_store*
    and *host_id*, the wait moves on to the runner the session is now bound to
    on that host rather than failing on one that can no longer connect. It stops
    following replacements after ``_MANAGED_RUNNER_REPLACEMENT_WAIT_S``.

    :param session_id: Session/conversation identifier.
    :param runner_id: Runner id returned by the host launch frame.
    :param tunnel_registry: Runner tunnel registry to wait on.
    :param tracker: Managed launch tracker to settle on failure.
    :param settle_failure: Publish and settle a timeout immediately. Callers
        with rollback work can defer settlement until cleanup finishes.
    :param conversation_store: Store to re-read the session's runner binding
        from at startup, on a rebind, or after a timeout. Pass ``None`` to wait
        only for *runner_id*.
    :param host_id: Host the runner was launched on. A binding to any other
        host is not followed.
    :param acknowledged: Whether the host confirmed it spawned *runner_id*. A
        spawned runner may still be booting or retrying a slow tunnel
        handshake, so it gets the same longer wait a message relaunch gives it.
    :returns: ``True`` when the runner connected; ``False`` on timeout.
    """
    from omnigent.server.managed_hosts import is_move_claim
    from omnigent.server.routes import sessions as _facade

    connect_timeout_s = _facade._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S
    if acknowledged:
        connect_timeout_s *= _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR
    follow_deadline = time.monotonic() + _facade._MANAGED_RUNNER_REPLACEMENT_WAIT_S
    awaited_runner_ids: set[str] = set()

    async def replacement_runner_id() -> str | None:
        """The runner the session is now bound to on this host, if the wait may move to it."""
        if conversation_store is None or host_id is None or time.monotonic() >= follow_deadline:
            return None
        try:
            bound = await asyncio.to_thread(
                conversation_store.get_profile_host_binding, session_id
            )
        except ConversationNotFoundError:
            return None
        if (
            time.monotonic() >= follow_deadline
            or bound.host_id != host_id
            or bound.runner_id is None
            or bound.runner_id in awaited_runner_ids
            or is_move_claim(bound.runner_id)
        ):
            return None
        return bound.runner_id

    with _runner_rebind_signal(session_id) as rebound:
        awaited_runner_ids.add(runner_id)
        replacement = await replacement_runner_id()
        while True:
            if replacement is not None:
                _logger.info(
                    "Managed runner %s was replaced by %s for session %s; "
                    "waiting for the replacement",
                    runner_id,
                    replacement,
                    session_id,
                    extra={"session_id": session_id},
                )
                runner_id = replacement
                connect_timeout_s = min(
                    _facade._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S
                    * _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR,
                    follow_deadline - time.monotonic(),
                )
            awaited_runner_ids.add(runner_id)
            replacement = None
            connect = asyncio.ensure_future(
                tunnel_registry.wait_for_runner(runner_id, timeout_s=connect_timeout_s)
            )
            try:
                # A relaunch replaces the binding long before the replaced
                # runner's wait would time out, so follow it as soon as it lands.
                while replacement is None:
                    rebind = asyncio.ensure_future(rebound.wait())
                    try:
                        await asyncio.wait({connect, rebind}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        rebind.cancel()
                    if connect.done():
                        break
                    rebound.clear()
                    replacement = await replacement_runner_id()
            finally:
                if not connect.done():
                    connect.cancel()
                    await asyncio.gather(connect, return_exceptions=True)
            if not connect.cancelled() and connect.result() is not None:
                return True
            if replacement is None:
                replacement = await replacement_runner_id()
            if replacement is None:
                break
    _logger.error(
        "Managed runner connection timed out",
        extra=debug_event(
            "runner_connect_failed",
            session_id=session_id,
            runner_id=runner_id,
            stage="runner_connect",
            error_code="runner_connect_timeout",
        ),
    )
    reason = "managed runner did not connect after launch"
    if settle_failure:
        tracker.fail(session_id, reason)
        _publish_sandbox_status(session_id, "failed", reason)
    return False


class ManagedLaunchWaitTimeoutError(OmnigentError):
    """A wait on a managed launch ran out while the launch was still running.

    A ``runner_unavailable`` error like any other rendezvous failure; its own type
    lets a caller tell "still starting" from a launch that failed.

    :param message: The user-facing reason, e.g. ``"The session's managed sandbox
        is still provisioning; try again shortly"``.
    :param provider_hint: The provider's recovery guidance read at the timeout, or
        ``None`` when it offered none.
    """

    def __init__(self, message: str, *, provider_hint: str | None) -> None:
        super().__init__(message, code=ErrorCode.RUNNER_UNAVAILABLE)
        self.provider_hint = provider_hint


def _managed_launch_failed(reason: str) -> OmnigentError:
    """Report the current unbound failure, including legacy launches without detail."""
    return OmnigentError(
        LAUNCH_FAILED_MESSAGE_PREFIX
        + (f": {reason}" if reason else "; choose a sandbox to try again."),
        code=ErrorCode.MANAGED_LAUNCH_FAILED,
    )


async def _await_settled_managed_launch(
    launch: ManagedLaunch,
    conv: Conversation | None = None,
    conversation_store: ConversationStore | None = None,
    *,
    timeout_s: float | None = None,
) -> None:
    """
    Block until a managed launch settles, raising its failure.

    The rendezvous a message POST takes when it races a background
    managed launch (create-time provisioning or a dead-sandbox
    relaunch): resolve as soon as the launch settles, surface the
    recorded reason when it failed, and give up with a clear retry
    hint when the launch outlives the rendezvous budget. A launch whose
    provisioned sandbox's host has not registered says so instead,
    with the provider's recovery guidance when it offers some.

    :param launch: The session's tracker entry.
    :param conv: Session as read before the wait, or ``None`` for a wake-only wait.
    :param conversation_store: Store to check for a newer binding or startup claim on
        failure, omitted for a wake-only wait.
    :param timeout_s: The wait's budget, or ``None`` for the rendezvous budget.
    :raises ManagedLaunchWaitTimeoutError: 503 when the launch is still
        running at the timeout.
    :raises OmnigentError: 503 for a wake or superseded failure, 409 for the current
        unbound failure, or 404 if the session was deleted.
    """
    from omnigent.server.managed_hosts import (
        MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S,
        read_provider_recovery_hint,
    )

    try:
        await asyncio.wait_for(
            launch.settled.wait(),
            timeout=MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S if timeout_s is None else timeout_s,
        )
    except TimeoutError:
        message = "The session's managed sandbox is still provisioning; try again shortly"
        hint = None
        # The hint is bound only while a provisioned sandbox's host registers.
        if (hint_callback := launch.host_online_failure_hint) is not None:
            hint = await read_provider_recovery_hint(hint_callback)
            message = (
                "The host in the session's managed sandbox has not connected to the server"
                + (f" — {hint}" if hint else " yet; try again shortly")
            )
        # Provider advice can outlast the launch; its settled outcome takes precedence.
        if not launch.settled.is_set():
            raise ManagedLaunchWaitTimeoutError(message, provider_hint=hint) from None
    if launch.error is None:
        return
    if conv is None or conv.host_id is not None or conversation_store is None:
        raise OmnigentError(
            f"{LAUNCH_FAILED_MESSAGE_PREFIX}: {launch.error}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )

    # Another replica can replace the attempt while this waiter is parked.
    current = await asyncio.to_thread(
        conversation_store.get_conversation,
        conv.id,
        label_keys=(STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS),
    )
    if current is None:
        raise _session_not_found()
    if (reason := failed_managed_launch_reason(current)) is not None:
        raise _managed_launch_failed(reason)
    if launch.owns_startup_failure(current):
        raise _managed_launch_failed(launch.error)
    raise OmnigentError(
        "The session's sandbox changed while starting. Try again.",
        code=ErrorCode.RUNNER_UNAVAILABLE,
    )


async def _get_runner_client_for_resource_access(
    *args: Any, **kwargs: Any
) -> httpx.AsyncClient | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._get_runner_client_for_resource_access(*args, **kwargs)


async def _get_runner_client_for_resource_access_impl(
    session_id: str,
    *,
    conversation: Conversation | None = None,
    for_control: bool = False,
) -> httpx.AsyncClient | None:
    """Return the authoritative runner client for session resources.

    Requires the session to be bound to a runner via
    ``PATCH /v1/sessions/{id}``; raises ``conflict`` otherwise. If no
    runner router is configured (unit-test/in-process setups), callers
    may fall back to local registries. ``conversation`` reuses the row
    already loaded during authorization.
    """
    from omnigent.runtime import get_runner_client, get_runner_router

    runner_router = get_runner_router()
    if runner_router is not None:
        resolve: Callable[..., RoutedRunner] = (
            runner_router.client_for_session_control
            if for_control
            else runner_router.client_for_session_resources
        )
        if conversation is None:
            routed_runner = await asyncio.to_thread(resolve, session_id)
        else:
            routed_runner = await asyncio.to_thread(
                resolve,
                session_id,
                conversation=conversation,
            )
        return routed_runner.client
    return cast("httpx.AsyncClient | None", get_runner_client())


# Client-safe message for a session whose bound agent no longer resolves.
# Mirrors the native-terminal payload's wording: never forward the runner's
# internal resolver text, which names the resolver and the raw agent id.
_SESSION_AGENT_MISSING_CLIENT_MESSAGE = SESSION_AGENT_MISSING_MESSAGE


def _raise_if_session_agent_missing_payload(payload: object) -> None:
    """Re-raise a runner ``session_agent_missing`` error body as a typed 410.

    Inspects an already-parsed runner error body for the typed
    ``session_agent_missing`` code and re-derives the ``OmnigentError``
    (``http_status`` 410, matching ``create_session_terminal``'s code
    passthrough) so server proxies surface the session-lifecycle condition
    instead of flattening it into a generic gateway failure or forwarding
    the runner's raw message. Uses a fixed client-safe message — never the
    runner's internal resolver text. No-op for any other body or code.

    :param payload: Parsed runner response body, e.g. ``resp.json()``.
    :raises OmnigentError: Typed ``session_agent_missing`` (HTTP 410).
    """
    if not isinstance(payload, dict):
        return
    error = payload.get("error")
    if isinstance(error, dict) and error.get("code") == ErrorCode.SESSION_AGENT_MISSING:
        raise OmnigentError(
            _SESSION_AGENT_MISSING_CLIENT_MESSAGE,
            code=ErrorCode.SESSION_AGENT_MISSING,
        )


def _raise_if_runner_session_agent_missing(resp: httpx.Response) -> None:
    """Re-raise a runner ``session_agent_missing`` error as a typed 410.

    Response-level wrapper over
    :func:`_raise_if_session_agent_missing_payload` for proxies that hold
    the raw ``httpx.Response``. No-op for a non-JSON payload.

    :param resp: Runner HTTP response with a non-2xx status.
    :raises OmnigentError: Typed ``session_agent_missing`` (HTTP 410).
    """
    try:
        payload: object = resp.json()
    except ValueError:
        return
    _raise_if_session_agent_missing_payload(payload)


async def _proxy_get_session_resources_to_runner(
    runner_client: httpx.AsyncClient,
    session_id: str,
    resource_type: str | None = None,
) -> SessionResourcePaginatedList:
    """Proxy ``GET /resources`` to the runner with strict validation.

    :param runner_client: HTTP client bound to the session's runner.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param resource_type: Optional ``?type=`` filter forwarded to the
        runner, e.g. ``"environment"``. ``None`` returns all types.
    :returns: The runner's validated resource page.
    :raises OmnigentError: Typed ``session_agent_missing`` (410) re-derived
        from the runner body when the session's agent is gone.
    :raises HTTPException: 502 on any other runner failure or malformed
        response.
    """
    try:
        resp = await runner_client.get(
            f"/v1/sessions/{session_id}/resources",
            # Runner-side list_session_resources applies the type filter.
            params={"type": resource_type} if resource_type else None,
            timeout=10.0,
        )
        if resp.status_code != 200:
            # Re-derive the typed session-lifecycle 410 (agent deleted or
            # rebound) instead of flattening it to a generic 502.
            _raise_if_runner_session_agent_missing(resp)
            _logger.warning(
                "session resources: runner returned %d for session=%s",
                resp.status_code,
                session_id,
                extra={"session_id": session_id},
            )
            raise HTTPException(
                status_code=502,
                detail="runner session-resources endpoint failed",
            )

        try:
            body = resp.json()
            if not isinstance(body, dict):
                raise TypeError("response body must be an object")
            page = SessionResourceListPage.model_validate(body)
        except (TypeError, ValueError, ValidationError) as exc:
            _logger.warning(
                "session resources: malformed runner response for session=%s: %s",
                session_id,
                exc,
                extra={"session_id": session_id},
            )
            raise HTTPException(
                status_code=502,
                detail="runner session-resources endpoint returned malformed response",
            ) from exc

        return SessionResourcePaginatedList(
            data=page.data,
            first_id=page.first_id,
            last_id=page.last_id,
            has_more=page.has_more,
        )
    except HTTPException:
        raise
    except (httpx.HTTPError, ConnectionError) as exc:
        _logger.warning(
            "session resources: runner call failed for session=%s (%s)",
            session_id,
            exc,
            extra={"session_id": session_id},
        )
        raise HTTPException(
            status_code=502,
            detail="runner session-resources endpoint unavailable",
        ) from exc


def _native_coding_agent_for_session(
    conv: Conversation, *, agent: Agent | None = None
) -> NativeCodingAgent | None:
    """
    Resolve native terminal metadata for a session, by wrapper label OR harness.

    Two independent signals identify a native session, because native message
    handling must NOT be coupled to the terminal-first presentation labels:

    * the ``omnigent.wrapper`` presentation label — set for the built-in
      terminal-first wrapper sessions (``omnigent claude`` / ``omnigent
      codex``); resolved directly and cheaply here (short-circuits the harness
      load below); and
    * the bound agent's RESOLVED harness — for a CUSTOM agent that declares a
      native harness (e.g. a user ``polly`` orchestrator with
      ``executor.harness: codex-native``) but is intentionally CHAT-first, so
      it carries no wrapper label. Its runner still runs a native transcript
      forwarder (the single writer for the conversation), so its web messages
      must take the same native single-writer path — else the inbound user
      message is persisted AP-side AND mirrored by the forwarder, landing
      twice. Resolved via :func:`_resolve_harness` (honors a per-session
      ``harness_override``), independent of the presentation labels; SDK
      harnesses resolve to ``None``.

    :param conv: Conversation row for the target session.
    :param agent: The session's already-loaded agent, when available.
    :returns: The :class:`NativeCodingAgent` for the session's harness, or
        ``None`` when it is not a native terminal harness.
    """
    wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
    native_agent = native_coding_agent_for_wrapper_label(wrapper)
    if native_agent is not None:
        return native_agent
    harness = _resolve_harness(conv, agent=agent) if agent is not None else _resolve_harness(conv)
    return native_coding_agent_for_harness(harness)


def _native_terminal_name_for_harness(harness: str) -> str:
    """
    Return the runner terminal resource name for a native harness.

    :param harness: Native harness identifier, e.g. ``"codex-native"``.
    :returns: Terminal resource name, e.g. ``"codex"``.
    :raises OmnigentError: If *harness* is not a supported native
        terminal harness.
    """
    native_agent = native_coding_agent_for_harness(harness)
    if native_agent is not None:
        return native_agent.terminal_name
    raise OmnigentError(
        "Unsupported native terminal session",
        code=ErrorCode.INVALID_INPUT,
    )


def _native_terminal_failure_from_runner_response(
    resp: httpx.Response,
    *,
    display_name: str,
) -> _NativeTerminalEnsureOutcome:
    """
    Convert a failed runner terminal-ensure response into an error and safe evidence.

    The runner's terminal ensure endpoint must return structured
    ``{"error": {"code": ..., "message": ...}}`` for definitive startup
    failures (for example a missing native CLI). Preserve that message
    exactly so the transcript shows the real cause. If the runner returns
    an opaque framework 500 body such as ``"Internal Server Error"``,
    surface an explicit malformed-runner-response error instead of
    inventing a native terminal cause.

    :param resp: Non-2xx response from
        ``POST /v1/sessions/{id}/resources/terminals``.
    :param display_name: Human-readable runtime name, e.g. ``"Codex"``.
    :returns: A definitive error suitable for persistence and optional bounded
        failure evidence for the existing failed-status log.
    """
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        raw_error = body.get("error")
        if isinstance(raw_error, dict):
            raw_code = raw_error.get("code")
            raw_message = raw_error.get("message")
            if (
                isinstance(raw_code, str)
                and raw_code.strip()
                and isinstance(raw_message, str)
                and raw_message.strip()
            ):
                return _NativeTerminalEnsureOutcome(
                    error=ErrorData(source="execution", code=raw_code, message=raw_message),
                    failure_context=normalize_failure_context(body.get("failure_context")),
                )
    return _NativeTerminalEnsureOutcome(
        error=ErrorData(
            source="execution",
            code=_NATIVE_TERMINAL_ENSURE_FAILED_CODE,
            message=(
                f"Native {display_name} terminal ensure failed with malformed "
                f"runner response (HTTP {resp.status_code})."
            ),
        ),
        failure_context=normalize_failure_context(body.get("failure_context"))
        if isinstance(body, dict)
        else None,
    )


def _native_terminal_ensure_transport_error(
    exc: httpx.HTTPError | ConnectionError,
    *,
    display_name: str,
) -> ErrorData:
    """
    Convert runner transport failure during native terminal ensure.

    The message path has exactly one preflight path for native terminal
    readiness. If that path cannot reach the runner, fail the user turn
    explicitly instead of falling back to the old forward-and-wait path.

    :param exc: Transport exception from the ensure request, e.g.
        ``httpx.ConnectError("connection refused")`` or the bare
        ``ConnectionError("tunnel closed before request completed")``
        that ``WSTunnelTransport`` raises on tunnel close.
    :param display_name: Human-readable runtime name, e.g. ``"Codex"``.
    :returns: Error data suitable for a persisted ``type="error"``
        conversation item.
    """
    detail = str(exc).strip()
    message = f"Native {display_name} terminal ensure request failed."
    if detail:
        message = f"{message} {detail}"
    return ErrorData(
        source="execution",
        code=_NATIVE_TERMINAL_ENSURE_FAILED_CODE,
        message=message,
    )


@dataclass
class _NativeTerminalEnsureOutcome:
    """
    Result of a native terminal readiness probe.

    :param error: Error data when the runner definitively failed to
        create the terminal (fails the turn with a durable banner), or
        ``None`` when the terminal is ready / the failure was not
        definitive.
    :param policy_notice: Human-readable reason that tool-call policy
        enforcement is NOT active for this session (fail-open — codex too
        old or the hook could not be trusted), or ``None`` when
        enforcement is active. Non-fatal: surfaced once as a durable
        banner, never blocks the turn.
    :param failure_context: Optional normalized runner evidence, independent
        of the error's display text and status policy.
    """

    error: ErrorData | None
    policy_notice: str | None = None
    failure_context: FailureContext | None = None


def _policy_notice_from_ensure_response(resp: httpx.Response) -> str | None:
    """
    Extract a non-fatal policy-disabled notice from a 2xx ensure response.

    The runner attaches ``policy_hook_disabled_reason`` (once) to its
    terminal-ensure success body when the session degraded to no policy
    enforcement. A malformed / non-JSON body is treated as "no notice"
    rather than failing the (successful) readiness probe.

    :param resp: The runner's 2xx ensure response.
    :returns: The reason string, or ``None`` when absent / unparseable.
    """
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    reason = body.get("policy_hook_disabled_reason")
    return reason if isinstance(reason, str) and reason.strip() else None


def _publish_error_event(session_id: str, error: ErrorData) -> None:
    """
    Publish a live ``response.error`` event for a persisted error item.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param error: Durable error payload to mirror into SSE.
    :returns: None.
    """
    event = ErrorEvent(
        type="response.error",
        source=error.source,
        error=RetryErrorDetail(code=error.code, message=error.message),
    )
    session_stream.publish(session_id, event.model_dump())


#: Error code for a model change the terminal never applied.
_MODEL_CHANGE_NOT_APPLIED_CODE = "model_change_not_applied"


async def _surface_model_change_forward_failure(
    session_id: str,
    model: str | None,
    runner_result: _RunnerForwardResult | None,
    conversation_store: ConversationStore,
) -> bool:
    """
    Publish a visible notice when a native pane never took a model change.

    A PATCH persists ``model_override`` and then forwards the change to the
    runner, which types ``/model`` into the terminal. On a native terminal that
    injection is the ONLY thing that moves the model, so a dropped forward left
    the row (and the picker) claiming a model the pane was never on, silently.
    The return value lets the caller roll back bound model selections.

    Call only for native terminal sessions: every other harness re-reads the
    persisted value at its next turn boundary, so a dropped forward there is
    genuinely benign.

    Silent when no runner answered at all. That session is stopped or detached,
    and its relaunch reads ``model_override`` off the row, so nothing has
    diverged — the notice is for a session whose runner IS reachable and still
    did not switch the pane.

    A refusal the runner marks ``waiting_on_person`` (an open dialog, question
    or sign-in in the pane) is a persisted ``info`` notice rather than an
    error: the session keeps running and only needs the person's answer.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param model: The model that was persisted, or ``None`` when cleared.
    :param runner_result: HTTP result from the forward, or ``None`` when no
        runner was reachable.
    :param conversation_store: Store that persists a waiting-on-person notice.
    :returns: ``True`` when the runner rejected the change; ``False`` when it
        accepted the change or no runner answered.
    """
    if runner_result is None:
        _logger.info(
            "Model change for session=%s model=%r reached no runner; the launch will read it "
            "off the row",
            session_id,
            model,
            extra={"session_id": session_id},
        )
        return False
    if 200 <= runner_result.status_code < 300:
        return False
    reason = f"the runner returned status {runner_result.status_code}"
    waiting_on_person = False
    # The runner's own detail names the concrete cause (e.g. "a dialog may
    # be open in the pane"); carry it into the visible notice when present.
    with contextlib.suppress(ValueError, TypeError):
        parsed_body = json.loads(runner_result.body)
        detail = parsed_body.get("detail") if isinstance(parsed_body, dict) else None
        if isinstance(detail, str) and detail.strip():
            reason = f"{reason} ({detail.strip()})"
        waiting_on_person = (
            isinstance(parsed_body, dict) and parsed_body.get("waiting_on_person") is True
        )
    _logger.warning(
        "Model change not applied to the terminal for session=%s model=%r: %s (body=%s)",
        session_id,
        model,
        reason,
        runner_result.body,
        extra={"session_id": session_id},
    )
    target = model or "its default model"
    error = ErrorData(
        source="execution",
        code=_MODEL_CHANGE_NOT_APPLIED_CODE,
        message=(
            f"The terminal was not switched to {target}: {reason}. "
            "It is still running on its previous model."
        ),
    )
    if waiting_on_person:
        notice = NewConversationItem(
            type="error",
            response_id=generate_task_id(),
            data=error.model_copy(update={"level": "info"}),
        )
        try:
            persisted = await asyncio.to_thread(conversation_store.append, session_id, [notice])
        except Exception:  # noqa: BLE001 - fall back to the live error so the picker settles.
            _logger.warning(
                "Failed to persist model-change notice for session %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        else:
            if persisted:
                _publish_external_conversation_item(session_id, persisted[0])
                return True
    _publish_error_event(session_id, error)
    return True


async def _persist_native_policy_notice(
    session_id: str,
    conversation_store: ConversationStore,
    reason: str,
) -> None:
    """
    Persist + publish a non-fatal "policy not enforced" banner.

    The runner reports (once, via the terminal-ensure success response)
    that a native codex session started but tool-call policy enforcement
    is inactive (fail-open: codex too old, or the policy hook could not be
    trusted). This records a durable ``type="error"`` banner so the web UI
    shows the degraded-security state across refresh/reconnect, and
    mirrors it as a live ``response.error`` event. Unlike
    :func:`_persist_native_terminal_failure` it does NOT consume the user
    message or mark the turn failed — the terminal is up and the message
    still forwards; this is an advisory notice only.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conversation_store: Store used for the durable append.
    :param reason: Human-readable cause from the runner, e.g. ``"Codex CLI
        0.128.0 is older than 0.129.0; upgrade codex to enforce tool-call
        policies."``.
    :returns: None.
    """
    error = ErrorData(
        source="execution",
        code=_NATIVE_POLICY_NOT_ENFORCED_CODE,
        message=f"Tool-call policy enforcement is not active for this session: {reason}",
    )
    persisted = await _relay_persist_error_once(
        conversation_store,
        session_id,
        NewConversationItem(
            type="error",
            response_id=generate_task_id(),
            data=error,
        ),
    )
    # Mirror to live clients only when newly persisted (the runner's
    # one-shot flag already prevents re-surfacing; this dedups a same-turn
    # retry against an already-recorded notice).
    if persisted == "persisted":
        _logger.warning(
            "%s",
            error.message,
            extra=debug_event(
                _NATIVE_POLICY_NOT_ENFORCED_CODE,
                session_id=session_id,
                code=error.code,
                source=error.source,
            ),
        )
        _publish_error_event(session_id, error)


_DEFERRED_WAKE_NOT_RUN_CODE = "deferred_wake_not_run"
_DEFERRED_WAKE_NOT_RUN_MESSAGE = (
    "A wake-up set earlier in this session (a timer, background task, sub-agent result or "
    "workflow answer) was not run, because the user it would run as can no longer edit this "
    "session. Any results it would have announced are still in the session's inbox."
)


async def _persist_deferred_wake_not_run_notice(
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """
    Persist + publish the advisory recorded in place of a deferred wake that was not run.

    Like :func:`_persist_native_policy_notice` it consumes no queued input and fails no
    turn; it renders as a neutral notice (``level="info"``). It names no one, so other
    readers of the session don't learn who lost access. Repeats collapse until the next
    user message (see :func:`_relay_persist_error_once`).

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param conversation_store: Store used for the durable append.
    :returns: None.
    """
    error = ErrorData(
        source="execution",
        code=_DEFERRED_WAKE_NOT_RUN_CODE,
        message=_DEFERRED_WAKE_NOT_RUN_MESSAGE,
        # A notice, not a failure: no error card or sidebar error badge.
        level="info",
    )
    persisted = await _relay_persist_error_once(
        conversation_store,
        session_id,
        NewConversationItem(type="error", response_id=generate_task_id(), data=error),
    )
    if persisted != "persisted":
        return
    # Published as the stored item, like the workspace-recreated notice, so live clients
    # render it at its info level rather than as a turn error.
    latest = await asyncio.to_thread(
        conversation_store.list_items, session_id, limit=1, order="desc"
    )
    for item in latest.data:
        if isinstance(item.data, ErrorData) and item.data.code == _DEFERRED_WAKE_NOT_RUN_CODE:
            _publish_external_conversation_item(session_id, item)


def _extract_claude_native_runner_failure(resp: httpx.Response) -> str | None:
    """
    Return a harness failure message from a runner SSE response.

    Runner ``POST /v1/sessions/{id}/events`` returns HTTP 200 for a
    syntactically valid harness stream even when the harness emits
    ``response.failed``. Claude-native Omnigent forwarding must treat that
    as failed injection, otherwise the web UI would believe a message
    reached the terminal when ``tmux send-keys`` actually failed.

    :param resp: Completed runner response.
    :returns: Failure message, or ``None`` when no failure event is
        present.
    """
    content_type = resp.headers.get("content-type", "")
    text = resp.text
    if "text/event-stream" not in content_type and "response.failed" not in text:
        return None
    for frame in text.split("\n\n"):
        data_lines = [
            line.removeprefix("data:").strip()
            for line in frame.splitlines()
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        try:
            payload = json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or payload.get("type") != "response.failed":
            continue
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("detail")
            if isinstance(message, str) and message:
                return message
            return json.dumps(error, sort_keys=True)
        if isinstance(error, str) and error:
            return error
        return "runner reported response.failed"
    return None


async def _forward_session_change_to_runner(
    *args: Any, **kwargs: Any
) -> _RunnerForwardResult | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._forward_session_change_to_runner(*args, **kwargs)


#: Forward budget for a control event the runner answers by driving the TUI.
#: The claude-native slash-command injector's worst case is ~16s (1s tmux
#: advertisement + 5s commit-poll + 10s submit-verify; the 4s dialog watch
#: only runs after a fast verify), so the default 5s budget could time out on
#: a legitimately-still-working injection and report a failure that did not
#: happen.
_TUI_INJECT_FORWARD_TIMEOUT_S = 20.0


async def _forward_session_change_to_runner_impl(
    session_id: str,
    runner_router: Any,
    event: dict[str, Any],
    timeout_s: float = 5.0,
) -> _RunnerForwardResult | None:
    """
    Best-effort POST a control event to the bound runner.

    Used for control inputs the runner dispatches by harness in its
    ``/v1/sessions/{id}/events`` handler — claude-native injects the
    corresponding slash command into the tmux pane; Codex-native applies
    settings through its app-server. Two kinds of caller use this:

    * PATCH-driven harness notifications (``effort_change``,
      ``model_change``) — native callers inspect refusals and can restore
      the previous selection; in-process harnesses re-read the persisted
      value at the next turn boundary.
    * Explicit ``compact`` — the caller inspects the returned status
      to decide whether the runner handled the control (claude-native,
      200) or the Omnigent server must run its own in-process compaction
      (204 / no runner). See the ``compact`` branch in
      :func:`post_event`.

    Mirrors the interrupt-forward fallback chain: prefer the per-
    session router binding, fall back to the global runner client
    (in-process / test setups where the router hasn't bound the
    session). When neither resolves to a client, the POST is silently
    skipped — the persisted value on the Omnigent side is the authoritative
    fallback, picked up by the next spawn.

    Non-2xx runner responses (e.g. 503 when the tmux pane isn't
    advertised yet) are logged as warnings so the failure surfaces
    in the Omnigent log — otherwise the POST succeeds at the httpx layer
    and the status would be silently dropped.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param runner_router: The session's ``RunnerRouter`` (may be
        ``None`` in tests / in-process setups).
    :param event: The ``/events`` POST body, e.g.
        ``{"type": "effort_change", "effort": "high"}``,
        ``{"type": "model_change", "model": "claude-opus-4-7"}``, or
        ``{"type": "compact"}``.
    :param timeout_s: Request budget, e.g. ``5.0``. Callers whose event the
        runner answers by driving the TUI pass
        :data:`_TUI_INJECT_FORWARD_TIMEOUT_S`.
    :returns: The runner's HTTP status/body, or ``None`` when no
        runner client could be resolved or the POST failed at the
        transport layer (in both cases the AP-side persisted value /
        operation is the authoritative fallback).
    """
    from omnigent.runtime import get_runner_client
    from omnigent.server.runtime_compatibility import RuntimeSupportError

    event_type = event.get("type")
    try:
        if event_type in (
            "interrupt",
            "run_in_background",
            "cost_approval_popup",
            "policy_blocked_notice",
        ):
            runner_client = await _get_runner_client(session_id, runner_router, for_control=True)
        else:
            runner_client = await _get_runner_client(session_id, runner_router)
    except OmnigentError as exc:
        if event_type not in ("effort_change", "model_change") or not (
            isinstance(exc, RuntimeSupportError)
            or exc.code == ErrorCode.RUNNER_CAPABILITY_MISMATCH
        ):
            raise
        _logger.warning(
            "Session-change forward skipped for session=%s type=%s: %s",
            session_id,
            event_type,
            exc,
        )
        return None
    if runner_client is None:
        runner_client = cast("httpx.AsyncClient | None", get_runner_client())
    if runner_client is None:
        return None
    try:
        resp = await runner_client.post(
            f"/v1/sessions/{session_id}/events",
            json=event,
            timeout=timeout_s,
        )
    except (httpx.HTTPError, ConnectionError):
        # Transport-level miss (runner asleep, tunnel still reconnecting). The
        # persisted AP-side value stays authoritative and the runner re-reads it,
        # so this is a recovered condition — WARNING, matching the non-2xx branch
        # below rather than out-ranking it.
        _logger.warning(
            "Session-change forward did not reach the runner for session=%r type=%r; "
            "the persisted value remains authoritative",
            session_id,
            event.get("type"),
            exc_info=True,
            extra={"session_id": session_id},
        )
        return None
    if resp.status_code >= 400:
        _logger.warning(
            "Session-change forward rejected for session=%s type=%r status=%s body=%s",
            session_id,
            event.get("type"),
            resp.status_code,
            resp.text,
            extra={"session_id": session_id},
        )
    return _RunnerForwardResult(status_code=resp.status_code, body=resp.text)


async def _session_change_runner_resolvable(
    session_id: str,
    runner_router: Any,
) -> bool:
    """
    Whether :func:`_forward_session_change_to_runner` would find a runner.

    Separates "no runner bound yet" (e.g. the sandbox is still starting, so the
    next spawn reads the persisted value) from a forward that failed in transit.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param runner_router: The session's ``RunnerRouter``, or ``None``.
    :returns: ``True`` when a runner client resolves for the session.
    """
    from omnigent.runtime import get_runner_client

    if await _get_runner_client(session_id, runner_router) is not None:
        return True
    return get_runner_client() is not None


async def _stop_session_via_runner(*args: Any, **kwargs: Any) -> bool:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._stop_session_via_runner(*args, **kwargs)


async def _stop_session_via_runner_impl(
    session_id: str,
    runner_router: Any,
    *,
    conversation: Conversation | None = None,
) -> bool:
    """
    Forward a ``stop_session`` request to the bound runner, surfacing
    failures to the caller instead of swallowing them.

    Unlike :func:`_forward_session_change_to_runner` (used for
    ``effort_change`` / ``model_change``, where a dropped forward is
    benign — the runner re-reads the persisted value at the next turn),
    a failed ``stop_session`` means the session is *still alive*. The
    web UI's "Stop session" action is destructive and treats a 2xx as
    success (it closes the confirmation dialog), so a swallowed failure
    would tell the user the session stopped when it did not. This
    helper therefore raises on a transport error or non-2xx runner
    response.

    Without a supplied conversation, resolution mirrors the best-effort
    helper's fallback chain: prefer the per-session router binding, fall back to the
    global runner client (in-process / test setups). When neither
    resolves to a client there is no live runner bound — the session is
    not running on any runner, so the stop is a no-op success and this
    returns ``False`` without raising (the caller uses that to discard
    the turn fence it installed, since no runner means nothing else
    would ever lift it).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param runner_router: The session's ``RunnerRouter`` (may be
        ``None`` in tests / in-process setups).
    :param conversation: Pin control routing to this validated binding, without fallback.
    :returns: ``True`` if the stop was delivered to a runner (2xx),
        ``False`` if no runner client resolved (nothing forwarded).
    :raises OmnigentError: ``RUNNER_UNAVAILABLE`` (HTTP 503) if the
        runner could not be reached or reported a non-2xx — e.g. the
        claude-native tmux pane is wedged and ``kill_session`` failed.
        The web UI maps this to a visible "stop failed" state rather
        than closing the dialog as if the session stopped.
    """
    from omnigent.runtime import get_runner_client

    if conversation is None:
        runner_client = await _get_runner_client(session_id, runner_router, for_control=True)
    else:
        runner_client = await _get_runner_client(
            session_id, runner_router, conversation=conversation, for_control=True
        )
    if runner_client is None and conversation is None:
        runner_client = cast("httpx.AsyncClient | None", get_runner_client())
    if runner_client is None:
        return False
    try:
        resp = await runner_client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": _STOP_SESSION_TYPE},
            timeout=5.0,
        )
    except (httpx.HTTPError, ConnectionError) as exc:
        # WSTunnelTransport raises bare ConnectionError on tunnel close.
        raise OmnigentError(
            f"Could not reach the runner to stop session {session_id!r}: {exc}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    if resp.status_code >= 400:
        raise OmnigentError(
            f"Runner failed to stop session {session_id!r} "
            f"(status {resp.status_code}): {resp.text}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    return True


@dataclass
class _HostRunnerStopAttempt:
    """Track frame handoff and explicit rejection across caller cancellation."""

    dispatched: bool = False
    rejected: bool = False


async def _stop_session_host_runner(
    session_id: str,
    host_id: str,
    runner_id: str,
    host_registry: Any,
    *,
    expect_already_stopped: bool = False,
    attempt: _HostRunnerStopAttempt | None = None,
) -> bool:
    """
    Terminate the host-launched runner backing a host-spawned session.

    "Stop session" on a host-spawned session must end the dedicated runner
    subprocess the host launched for it — there is exactly one runner per
    host-launched session (see ``POST /v1/hosts/{host_id}/runners`` and the
    host-launch branch of session create). Killing the ``claude`` tmux pane
    via :func:`_stop_session_via_runner` is not enough on its own: the
    runner stays connected, so ``GET /health`` keeps reporting
    ``runner_online: true`` for the session and the web UI never shows it as
    disconnected — new messages are accepted and hang on "working" against a
    dead pane.

    Bringing the runner's tunnel down is what flips ``runner_online`` to
    ``false``; ``_on_runner_disconnect`` then marks the session and the web
    UI renders the "Agent disconnected — click to show reconnect command"
    banner, identical to the end state a CLI-launched session reaches when
    its process exits.

    Best-effort by design: the pane is already gone before this runs, so a
    host that is offline, was replaced, or is slow to acknowledge is logged
    and swallowed rather than failing the whole Stop. In the common case —
    the host's ``omnigent host`` tunnel is open while the user drives
    the web UI — the stop is delivered and the runner exits. The runner this
    targets is read from the caller's own (owner-gated) session row, so it
    can only ever stop the runner bound to that session.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param host_id: Owning host identifier from the session row, e.g.
        ``"host_a1b2c3d4..."``.
    :param runner_id: Runner bound to the session, e.g.
        ``"runner_token_abc123..."``.
    :param host_registry: The :class:`HostRegistry` tracking live host
        tunnels on this replica, or ``None`` when host support is not wired
        (in-process / test setups without a host tunnel).
    :param expect_already_stopped: Log a host-reported ``failed`` at debug
        instead of warning, for callers that race another reaper for the same
        runner (the relaunch belt: see
        :func:`_spawn_superseded_runner_stop`). Delivery failures still warn.
    :param attempt: Optional caller-owned progress record that survives cancellation.
    :returns: ``True`` after a successful acknowledgement; ``False`` for an
        unavailable host, rejected send, timeout, or host-reported failure.
        A dispatched stop can still finish after a timeout or cancellation;
        ``attempt`` distinguishes that uncertainty from definitive rejection.
    """
    if host_registry is None:
        return False
    conn = host_registry.get(host_id)
    if conn is None:
        _logger.warning(
            "Cannot stop runner %s for session %s: host %s is offline; "
            "the runner may linger online and the session will not show as "
            "disconnected",
            runner_id,
            session_id,
            host_id,
            extra={"session_id": session_id},
        )
        return False
    from omnigent.host.frames import HostStopRunnerFrame, encode_host_frame

    request_id = secrets.token_hex(8)
    future: asyncio.Future[dict[str, str | None]] = asyncio.get_running_loop().create_future()
    conn.pending_stops[request_id] = future
    stop_frame = encode_host_frame(
        HostStopRunnerFrame(request_id=request_id, runner_id=runner_id),
    )
    try:
        try:
            host_registry.send_text(conn, stop_frame)
        except ConnectionError:
            _logger.warning(
                "Cannot stop runner %s for session %s: host %s connection was replaced",
                runner_id,
                session_id,
                host_id,
                extra={"session_id": session_id},
            )
            return False
        if attempt is not None:
            attempt.dispatched = True
        try:
            result = await asyncio.wait_for(
                future,
                timeout=_STOP_RUNNER_RESULT_TIMEOUT_S,
            )
        except TimeoutError:
            _logger.warning(
                "Host %s did not acknowledge stop of runner %s for session %s",
                host_id,
                runner_id,
                session_id,
                extra={"session_id": session_id},
            )
            return False
    finally:
        conn.pending_stops.pop(request_id, None)
    if result.get("status") == "failed":
        if attempt is not None:
            attempt.rejected = True
        # An unknown runner means someone already reaped it. Expected for the
        # relaunch belt, which the host's own supersession normally beats, so
        # a warning there would report a successful reap as a failure.
        (_logger.debug if expect_already_stopped else _logger.warning)(
            "Host %s failed to stop runner %s for session %s: %s",
            host_id,
            runner_id,
            session_id,
            result.get("error"),
            extra={"session_id": session_id},
        )
        return False
    return True


def _build_new_item(
    body: SessionEventInput,
    response_id: str,
    created_by: str | None = None,
    *,
    adopt_stable_id: bool = False,
) -> NewConversationItem:
    """
    Construct a :class:`NewConversationItem` from a POSTed event.

    Validates the data payload via ``parse_item_data`` and wraps the
    result with the response_id linkage required by the conversation
    store.

    The item *type* is checked at the route boundary, but ``data`` is a
    free-form dict there, so a caller can name a known type and omit the
    fields it requires — ``{"type": "message"}`` with no ``role`` or
    ``content`` is the shape seen in production. That is bad input, so the
    raised ``ValidationError`` becomes an
    :class:`~omnigent.errors.OmnigentError` the caller can act on rather
    than escaping as an unhandled 500.

    :param body: Validated event input — guaranteed to be a known
        item type (the route checked ``_ALLOWED_EVENT_TYPES``).
    :param response_id: The task id the new item should be tagged
        with — either the steered active task or a freshly-created
        one.
    :param created_by: Authenticated identity of the actor posting
        the event, recorded for per-message attribution. ``None`` in
        single-user mode.
    :param adopt_stable_id: Persist a web user message under the
        client-minted ``stable_id`` it carries (see
        :func:`_web_send_stable_id`). Off by default so seeded and
        replayed items keep store-assigned ids.
    :returns: A :class:`NewConversationItem` ready for delivery
        or persistence.
    :raises OmnigentError: When ``body.data`` does not satisfy the
        payload schema for ``body.type``.
    """
    item_data = {"type": body.type, **body.data}
    if isinstance(item_data.get("startup_options"), dict):
        item_data["startup_options"] = {
            key: value
            for key, value in item_data["startup_options"].items()
            if key
            not in {
                "user_authored",
                "factory_level_cap",
                "factory_source_session_id",
                "factory_delivery",
            }
        }

    if body.type == "terminal_command":
        # Direct events do not drain a web submission, regardless of producer claims.
        item_data["submission"] = {} if item_data.get("kind") == "input" else None
    try:
        data = parse_item_data(body.type, item_data)
    except ValidationError as exc:
        raise OmnigentError(
            f"invalid data for {body.type!r} item: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    if isinstance(data, MessageData) and data.role == "user" and not data.is_meta:
        data = data.model_copy(update={"user_authored": True})
    return NewConversationItem(
        type=body.type,
        response_id=response_id,
        data=data,
        created_by=created_by,
        stable_id=_web_send_stable_id(body) if adopt_stable_id else None,
    )


def _web_send_stable_id(body: SessionEventInput) -> str | None:
    """
    Return the client-minted stable id of a web user-message send, if usable.

    Persisting the send under its 32-hex ``stable_id`` makes the append idempotent
    on retry and lets the client recognize its own send coming back after a lost
    acknowledgement. Same shape gate as the native pending-input path.

    :param body: Validated event input.
    :returns: The stable id for a user message carrying a well-formed one, else ``None``.
    """
    raw_stable_id = body.data.get("stable_id")
    if (
        body.type == "message"
        and body.data.get("role") == "user"
        and isinstance(raw_stable_id, str)
        and re.fullmatch(r"[0-9a-f]{32}", raw_stable_id)
    ):
        return raw_stable_id
    return None


def _stable_id_reuse_is_exact_retry(
    persisted: ConversationItem, item: NewConversationItem
) -> bool:
    """
    Tell whether a send deduplicated by its stable id is a retry of that item.

    The store answers a repeated ``stable_id`` with the persisted item instead of
    inserting, which is right for the retry of a send whose acknowledgement was
    lost. A different body from the same author is not an error: web bundles
    from before the server adopted client ids resend an edited restored draft
    under the original id, and must keep working while such tabs stay open. The
    caller persists that body under a store-assigned id. Another author reusing
    a visible id is refused so a prompt can never run under someone else's item.

    :param persisted: The item the store returned, flagged ``deduplicated``.
    :param item: The item built from the request being persisted.
    :returns: ``True`` for a byte-identical retry, ``False`` for another body
        from the same author.
    :raises OmnigentError: ``CONFLICT`` when the author differs.
    """
    if persisted.created_by != item.created_by:
        raise OmnigentError(
            f"stable_id {item.stable_id!r} already names another author's item in this session",
            code=ErrorCode.CONFLICT,
        )
    persisted_payload = persisted.data.model_dump(mode="json", by_alias=True)
    request_payload = item.data.model_dump(mode="json", by_alias=True)
    for payload in (persisted_payload, request_payload):
        if isinstance(options := payload.get("startup_options"), dict):
            options.pop("user_authored", None)
    # A server stamps the runtime origin and an older or newer one may not, so a
    # retry must not read as a different body over that stamp alone.
    if {persisted_payload.get("origin"), request_payload.get("origin")} <= {
        None,
        RUNTIME_MESSAGE_ORIGIN,
    }:
        persisted_payload.pop("origin", None)
        request_payload.pop("origin", None)
    return persisted.type == item.type and persisted_payload == request_payload


def _parse_skill_slash_command(body: SessionEventInput) -> tuple[str, str]:
    """
    Validate and unpack a structured skill slash-command event.

    The REPL posts ``type="slash_command"`` for skill invocations.
    Other command kinds are surfaced by terminal transcript bridges
    through ``external_conversation_item`` and are not executable
    session inputs on this route.

    :param body: Validated event input with ``type="slash_command"``
        and data such as ``{"kind": "skill", "name": "grill-me",
        "arguments": "review this plan"}``.
    :returns: ``(skill_name, arguments)`` with whitespace-trimmed
        command name and raw argument text.
    :raises OmnigentError: If the payload is not a skill command
        or is missing a usable skill name / arguments string.
    """
    kind = body.data.get("kind", "skill")
    if kind != "skill":
        raise OmnigentError(
            "slash_command events only support kind='skill'; use the "
            "dedicated control event for built-in commands",
            code=ErrorCode.INVALID_INPUT,
        )
    name = body.data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise OmnigentError(
            "slash_command requires non-empty data.name",
            code=ErrorCode.INVALID_INPUT,
        )
    arguments = body.data.get("arguments", "")
    if not isinstance(arguments, str):
        raise OmnigentError(
            "slash_command data.arguments must be a string",
            code=ErrorCode.INVALID_INPUT,
        )
    return name.strip(), arguments


def _build_skill_slash_command_policy_body(body: SessionEventInput) -> SessionEventInput:
    """
    Build the user-message shape used for input policy evaluation.

    Skill commands inject a hidden meta message containing the full
    skill body, but input guardrails should evaluate the text the user
    actually typed, not the skill instructions maintained by the
    server. This preserves the legacy policy surface of
    ``/<skill> <arguments>`` without making bundled skill content
    policy-sensitive.

    :param body: Validated ``slash_command`` event body with data such
        as ``{"name": "grill-me", "arguments": "review this plan"}``.
    :returns: Synthetic user ``message`` event for policy evaluation.
    :raises OmnigentError: If the slash-command payload is invalid.
    """
    skill_name, arguments = _parse_skill_slash_command(body)
    command_text = f"/{skill_name}" if not arguments else f"/{skill_name} {arguments}"
    return SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": command_text}],
        },
    )


async def _resolve_skill_meta_text_via_runner(
    session_id: str,
    skill_name: str,
    arguments: str,
    runner_client: httpx.AsyncClient,
    *,
    legacy_name: str | None = None,
    session_skills: list[str] | None = None,
) -> str:
    """
    Resolve a skill's hidden ``<skill>`` meta text on the bound runner.

    Skill content is runner-owned: the runner reads the ``SKILL.md``
    body and resource files from the skill's directory on its own
    filesystem, so the embedded ``<path>`` and resource listing are
    valid where the harness executes. Wraps
    ``POST /v1/sessions/{id}/skills/resolve``.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param skill_name: Exact skill name to resolve, e.g.
        ``"code-review"``.
    :param arguments: Raw argument string typed after the slash
        command, e.g. ``"review this plan"``. Empty when none.
    :param runner_client: HTTP client pointed at the bound runner.
    :param legacy_name: The skill's frontmatter name, e.g. ``"code-review"``
        for directory ``review``. Retried once when the runner rejects
        ``skill_name`` but lists this name, as runners from before
        directory-name invocation do.
    :param session_skills: The skills a feature offers this session alone right
        now, e.g. ``["setup-project"]``, which the runner saves before resolving.
        ``None`` leaves the runner's saved offer as it is.
    :returns: The hidden ``<skill>`` meta text for a single
        ``input_text`` block.
    :raises OmnigentError: If the skill is not exposed for the session
        (the runner 404s with the available list), or the runner is
        unreachable / errors while resolving.
    """
    try:
        resp = await runner_client.post(
            f"/v1/sessions/{session_id}/skills/resolve",
            json={"name": skill_name, "arguments": arguments}
            | ({} if session_skills is None else {"session_skills": session_skills}),
            timeout=10.0,
        )
    except (httpx.HTTPError, ConnectionError) as exc:
        raise OmnigentError(
            f"Runner unreachable while resolving skill {skill_name!r}: {exc}",
            code=ErrorCode.INTERNAL_ERROR,
        ) from exc
    if resp.status_code not in (200, 404):
        # Re-derive the typed session-lifecycle 410 (agent deleted or
        # rebound) instead of flattening it into an INTERNAL_ERROR 500 —
        # the exact server-fault mis-attribution this code path must avoid.
        # This branch is reached because SESSION_AGENT_MISSING maps to 410
        # (non-404); if that HTTP mapping ever changed to 404, the 404 arm
        # below would swallow it as a skill-not-found INVALID_INPUT.
        _raise_if_runner_session_agent_missing(resp)
        raise OmnigentError(
            f"Runner failed to resolve skill {skill_name!r}: HTTP {resp.status_code}",
            code=ErrorCode.INTERNAL_ERROR,
        )
    # Parse the body once, guarded: a transport proxy / HTML error page /
    # non-object body must surface as a controlled runner failure, not an
    # uncaught 500.
    try:
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        raise OmnigentError(
            f"Runner returned a malformed skill resolution for {skill_name!r}: {exc}",
            code=ErrorCode.INTERNAL_ERROR,
        ) from exc
    if resp.status_code == 404:
        available = payload.get("available", [])
        if legacy_name is not None and isinstance(available, list) and legacy_name in available:
            return await _resolve_skill_meta_text_via_runner(
                session_id, legacy_name, arguments, runner_client
            )
        raise OmnigentError(
            f"Skill {skill_name!r} not found. Available skills: {available}",
            code=ErrorCode.INVALID_INPUT,
        )
    meta_text = payload.get("meta_text")
    if not isinstance(meta_text, str):
        raise OmnigentError(
            f"Runner returned malformed skill resolution for {skill_name!r}: missing 'meta_text'",
            code=ErrorCode.INTERNAL_ERROR,
        )
    return meta_text


async def _dispatch_skill_slash_command_to_runner(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    runner_client: httpx.AsyncClient,
    *,
    agent: Agent,
    has_mcp_servers: bool,
    created_by: str | None,
    legacy_skill_names: Mapping[str, str] | None = None,
    startup_input: StartupInputContext | None = None,
    runs_genie: bool = False,
) -> str:
    """
    Persist a skill slash command and forward hidden skill context.

    Skill content is runner-owned: this asks the bound runner to
    resolve the skill (``POST /v1/sessions/{id}/skills/resolve``) into
    its ``<skill>`` meta text, reading the ``SKILL.md`` body and
    resource files from the skill's directory *on the runner* — so the
    embedded ``<path>`` and resource listing are valid where the harness
    executes. The server then persists the result (runner-resolves,
    server-persists). Appends two conversation items with the same
    response id:

    * a visible ``slash_command`` item for the UI transcript;
    * a hidden ``message`` item with ``is_meta=True`` and ``user_authored=True``
      containing the full skill instructions for runner history replay.

    Only the hidden message is sent to the runner as input. The visible
    command is published as ``response.output_item.done`` after the
    runner accepts the event.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: Conversation row for ``session_id``.
    :param body: Structured ``slash_command`` event body.
    :param conversation_store: Store used to append both durable
        items.
    :param runner_client: HTTP client pointed at the bound runner.
    :param agent: Agent bound to the conversation.
    :param has_mcp_servers: ``True`` when the agent spec declares MCP
        servers; forwarded unchanged to the runner event.
    :param created_by: Authenticated actor id, e.g.
        ``"alice@example.com"``, or ``None`` in single-user mode.
    :param legacy_skill_names: Frontmatter names of the agent's bundled
        skills keyed by command, e.g. ``{"review": "code-review"}``, for
        runners that predate directory-name invocation.
    :returns: The persisted visible ``slash_command`` item id.
    :raises OmnigentError: If the skill is not exposed for the
        session, or the runner is unreachable while resolving it.
    """
    import uuid

    skill_name, arguments = _parse_skill_slash_command(body)
    from omnigent.spec.skill_sources import SESSION_FRAMEWORK_SKILLS

    meta_text = await _resolve_skill_meta_text_via_runner(
        session_id,
        skill_name,
        arguments,
        runner_client,
        legacy_name=(legacy_skill_names or {}).get(skill_name),
        # The menu offers these live, so their invocation carries the same live offer.
        session_skills=(
            sorted(await asyncio.to_thread(current_session_skills, conv))
            if skill_name in SESSION_FRAMEWORK_SKILLS
            else None
        ),
    )
    if startup_input is not None and not await startup_input.claim(
        conversation_store, session_id, conversation=conv
    ):
        return startup_input.input_id
    startup_input_id = startup_input.input_id if startup_input is not None else None

    response_id = f"turn_{uuid.uuid4().hex}"
    meta_content = [{"type": "input_text", "text": meta_text}]
    visible_item = NewConversationItem(
        type=_SLASH_COMMAND_TYPE,
        response_id=response_id,
        data=SlashCommandData(
            agent=agent.name,
            kind="skill",
            name=skill_name,
            arguments=arguments,
        ),
        created_by=created_by,
        stable_id=startup_input_id,
        replaces_pending_id=startup_input_id,
    )
    meta_item = NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(
            role="user",
            content=meta_content,
            is_meta=True,
            user_authored=True,
        ),
        created_by=created_by,
    )
    persisted_items = await asyncio.to_thread(
        conversation_store.append,
        session_id,
        [visible_item, meta_item],
    )
    visible = persisted_items[0]

    # Mirror the plain-message path's title seeding: a session whose FIRST
    # message is a skill invocation (web landing composer, REPL) would
    # otherwise keep a NULL title and the sidebar falls back to the
    # conversation id. Titled from the typed command ("/debate kafka…"),
    # NOT the hidden meta item — that's the full SKILL.md instruction blob.
    command_text = f"/{skill_name} {arguments}" if arguments else f"/{skill_name}"
    await _seed_missing_title(
        conv,
        [{"type": "input_text", "text": command_text}],
        conversation_store,
    )

    from omnigent.tools.browser_agent_tools import (
        browser_agent_tools_turn_flag,
        host_chrome_turn_flag,
    )

    runner_body: dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": meta_content,
        "agent_id": conv.agent_id,
        "agent_revision": mcp_selection_revision(agent.bundle_location, conv.labels),
        "model": agent.name,
        "has_mcp_servers": has_mcp_servers,
        # Live-renderer hint: the runner drops ``browser_*`` schemas for
        # the turn when no renderer is subscribed to the session stream.
        "browser_renderer_available": session_stream.has_subscribers(session_id),
        **browser_agent_tools_turn_flag(conv.labels),
        **host_chrome_turn_flag(),
        **child_questions_turn_flag(),
        # The forwarded message carries ``meta_content`` — i.e. the
        # META item (persisted_items[1]), not the user-visible item.
        # Hand the runner that id so a cold-cache reload drops the
        # right persisted copy (see _forward_event_to_runner).
        "persisted_item_id": persisted_items[1].id,
    }
    effective_runner_override = (
        body.model_override if body.model_override is not None else conv.model_override
    )
    if effective_runner_override is not None:
        runner_body["model_override"] = effective_runner_override
    # Per-session brain-harness override — create-time only, so no
    # per-event value exists; the persisted column is the source. The
    # "auto" sentinel is resolved to a concrete harness at first-message
    # time and never forwarded verbatim.
    if conv.harness_override is not None and conv.harness_override != "auto":
        runner_body["harness_override"] = conv.harness_override
    runner_body.update(genie_permission_turn_fields(conv, runs_genie=runs_genie))

    try:
        await runner_client.post(
            f"/v1/sessions/{session_id}/events",
            json=runner_body,
            timeout=_RUNNER_FORWARD_TIMEOUT,
        )
        event = OutputItemDoneEvent(type="response.output_item.done", item=visible.to_api_dict())
        session_stream.publish(session_id, event.model_dump())
    except (httpx.HTTPError, ConnectionError) as exc:
        _logger.exception(
            "Forward of skill slash command failed for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        _publish_status(session_id, "idle")
        raise OmnigentError(
            "Runner is unreachable; message was persisted but could not be delivered. "
            "The runner may be restarting — retry or spawn a new session.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    return visible.id


def _title_content_from_item(
    item: NewConversationItem | ConversationItem,
) -> list[dict[str, Any]]:
    """
    Extract title candidate content blocks from a session item.

    User ``message`` items contribute their text. A Skill ``slash_command``
    item (``kind == "skill"``) contributes its typed command, e.g.
    ``"/my-plugin:my-skill ARG-123"`` — a Claude Code native session whose
    first action is a Skill arrives over the transcript bridge as a
    ``slash_command``, not a user ``message``, so without this it stays
    untitled and the sidebar falls back to the generic "Claude Code" label
    (#851). CLI built-ins (``kind == "command"`` — ``/clear``, ``/compact``,
    ``/model``, …) are excluded so a surfaced built-in never becomes the
    session title. Tool results and assistant-shaped messages return an empty
    list so callers leave the conversation title unchanged.

    :param item: The parsed item being persisted, e.g. a user
        ``"message"`` item with input text content.
    :returns: Content blocks that may contribute to a synthesized
        title, e.g. ``[{"type": "input_text", "text": "Hello"}]``.
    """
    if item.type == _SLASH_COMMAND_TYPE:
        # Title a Skill-first session from the typed command; skip surfaced CLI
        # built-ins (kind == "command") which aren't meaningful session topics.
        if not isinstance(item.data, SlashCommandData) or item.data.kind != "skill":
            return []
        command = f"/{item.data.name}"
        arguments = item.data.arguments.strip()
        text = f"{command} {arguments}" if arguments else command
        return [{"type": "input_text", "text": text}]
    if item.type != "message":
        return []
    if not isinstance(item.data, MessageData):
        return []
    if item.data.role != "user":
        return []
    if item.data.is_meta:
        return []
    return item.data.content


async def _seed_missing_title(
    conv: Conversation,
    content: list[dict[str, Any]],
    conversation_store: ConversationStore,
) -> None:
    """
    Set an untitled conversation's title from message content blocks.

    No-op when the conversation already has a title or the blocks
    yield no usable text. Mutates ``conv.title`` in place on success
    so callers holding the row see the persisted value.

    :param conv: The conversation row for the session.
    :param content: Title-candidate blocks, e.g.
        ``[{"type": "input_text", "text": "/debate kafka vs sqs"}]``.
    :param conversation_store: Store used to persist the title.
    :returns: None.
    """
    if conv.title is not None:
        return
    title = saved_workflow_run_title(content) or synthesize_conversation_title(content)
    if title is None:
        return
    updated = await asyncio.to_thread(
        conversation_store.update_conversation,
        conv.id,
        title=title,
    )
    if updated is not None:
        conv.title = updated.title


async def _seed_missing_title_from_user_message(
    conv: Conversation,
    item: NewConversationItem,
    conversation_store: ConversationStore,
) -> None:
    """
    Set an untitled session's title from a user message.

    The app UI creates sessions with ``initial_items=[]`` and posts
    the first user message through ``POST /v1/sessions/{id}/events``.
    This helper also covers callers that pass initial items to
    ``POST /v1/sessions``. Non-user-message items are ignored, and
    already-titled conversations are left unchanged.

    :param conv: The conversation row for the session.
    :param item: The parsed item being persisted.
    :param conversation_store: Store used to persist the title.
    :returns: None.
    """
    await _seed_missing_title(conv, _title_content_from_item(item), conversation_store)


def _extract_user_text_for_routing(body: SessionEventInput) -> str:
    """Extract plain text from a user message event for the routing judge.

    Concatenates all ``input_text`` blocks in ``body.data["content"]``,
    returning the first 4 000 characters.  Returns ``""`` for non-message
    events or events with no text content.
    """
    content = body.data.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "input_text":
            text = block.get("text", "")
            if isinstance(text, str):
                parts.append(text)
    return " ".join(parts)[:4000]


async def _emit_server_routing_decision(
    session_id: str,
    conversation_store: ConversationStore,
    model: str,
    verdict: dict[str, Any],
    *,
    agent: str | None = None,
    scope: str = "turn",
    harness: str | None = None,
    decision_id: str | None = None,
    attempted_override: str | None = None,
) -> str | None:
    """Persist and publish a ``routing_decision`` transcript chip.

    Called by the server-side routing path before the turn is forwarded
    to the runner.  The chip shows the judge's model pick at turn start
    — the same UX the runner-side advisor produced, but driven entirely
    by the server.

    :param agent: Sub-agent name to include when mirroring a child
        session's routing decision into the parent's transcript.
    :param scope: What the decision governs, e.g. ``"child_session"``.
    :param harness: Harness the decision applies to, when it picked one.
    :param decision_id: Decision identity shared with the child-sessions
        API. ``None`` mints one.
    :param attempted_override: Model the spawning agent asked for and the
        router overrode — an LLM-supplied ``args.model``, or a native
        spawn's own ``requested_model``. ``None`` when nothing was asked
        for, or when the pick names the same arm as the ask.
    :returns: The decision id, so callers can join it onto the session
        row, or ``None`` when the payload failed validation and no chip
        was recorded.
    """
    import uuid

    rationale = verdict.get("rationale", "")
    applied = verdict.get("applied", True)
    resolved_decision_id = decision_id or str(uuid.uuid4())
    raw_model = verdict.get("raw_model")
    # Which router answered, so the chip can mark an AI-Gateway-routed decision.
    router_source = verdict.get("router_source")
    item_data: dict[str, Any] = {
        "model": model,
        "applied": bool(applied),
        "rationale": rationale if isinstance(rationale, str) else "",
        "scope": scope,
        "harness": harness,
        "decision_id": resolved_decision_id,
        "raw_model": raw_model if isinstance(raw_model, str) and raw_model else None,
        "attempted_override": attempted_override,
        "router_source": (
            router_source if isinstance(router_source, str) and router_source else None
        ),
    }
    if agent is not None:
        item_data["agent"] = agent
    try:
        parsed_data = parse_item_data("routing_decision", item_data)
    except (ValueError, TypeError):
        _logger.warning(
            "Server routing: failed to parse routing_decision data",
            extra={"session_id": session_id},
        )
        return None

    routing_item = NewConversationItem(
        type="routing_decision",
        response_id=f"routing_{uuid.uuid4().hex}",
        data=parsed_data,
    )
    try:
        persisted = await to_thread_joined(conversation_store.append, session_id, [routing_item])
        persisted_id: str | None = persisted[0].id if persisted else None
    except Exception:  # noqa: BLE001
        _logger.exception(
            "Server routing: routing_decision persist failed for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        persisted_id = None

    # Publish live event so the web UI renders the chip immediately.
    session_stream.publish(
        session_id,
        {
            "type": "response.output_item.done",
            "item": {
                "id": persisted_id,
                "type": "routing_decision",
                **item_data,
            },
        },
    )
    return resolved_decision_id


@dataclass
class _SessionEventDispatchResult:
    """
    Outcome of forwarding one item-event to the runner.

    :param item_id: Store-assigned id of the AP-persisted item, e.g.
        ``"item_abc123"``. ``None`` for the claude-native message
        bypass, which persists nothing AP-side.
    :param accepted: False when dispatch was handled without runner acceptance.
    :param pending_id: Id of the :mod:`omnigent.runtime.pending_inputs`
        entry recorded for a native-terminal web message, e.g.
        ``"pending_a1b2c3"`` — surfaced to the sender so it can adopt
        the id and dedupe against the snapshot. ``None`` for non-native
        events (already persisted, so no separate pending entry).
    :param rejected: Why the session could not take the message, when its
        native terminal definitively cannot start: the message is consumed
        into a failed turn and nothing will deliver it. Told to the sender,
        which otherwise reads the reply as a send that went through.
    """

    item_id: str | None
    pending_id: str | None
    accepted: bool = True
    rejected: str | None = None


async def _relay_persist_error_once(
    conversation_store: ConversationStore | None,
    session_id: str,
    item: NewConversationItem,
) -> Literal["persisted", "duplicate", "skipped", "failed"]:
    """
    Persist a runner error item unless the same error already exists.

    Native terminal startup can fail again on every runner reconnect.
    Dedupe by the visible payload ``(source, code, message)`` only
    when no user message has appeared since the matching error. That
    suppresses reconnect spam while still recording a new error for a
    user-initiated retry against the same broken terminal.

    :param conversation_store: Store instance, or ``None`` to skip.
    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param item: The candidate ``type="error"`` item.
    :returns: ``"persisted"`` if this call appended the item,
        ``"duplicate"`` if a matching recent error already exists,
        ``"skipped"`` if no store or non-error item was provided, or
        ``"failed"`` if the store operation failed.
    """
    if conversation_store is None:
        return "skipped"
    if not isinstance(item.data, ErrorData):
        return "skipped"
    try:
        recent = await asyncio.to_thread(
            conversation_store.list_items,
            session_id,
            limit=20,
            order="desc",
        )
        for existing in recent.data:
            if (
                existing.type == "message"
                and isinstance(existing.data, MessageData)
                and existing.data.role == "user"
            ):
                break
            if existing.type != "error" or not isinstance(existing.data, ErrorData):
                continue
            if (
                existing.data.source == item.data.source
                and existing.data.code == item.data.code
                and existing.data.message == item.data.message
            ):
                return "duplicate"
        persisted_items = await asyncio.to_thread(
            conversation_store.append,
            session_id,
            [item],
        )
        _logger.info(
            "Relay: error item persisted for session=%s code=%s",
            session_id,
            item.data.code,
            extra=debug_event(
                "error_item_persisted",
                session_id=session_id,
                code=item.data.code,
                level=item.data.level,
                source=item.data.source,
                item_id=persisted_items[0].id,
                response_id=persisted_items[0].response_id,
            ),
        )
        return "persisted"
    except Exception:  # noqa: BLE001
        _logger.exception(
            "Relay error persist failed for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return "failed"


async def _relay_persist(
    conversation_store: ConversationStore | None,
    session_id: str,
    item: NewConversationItem,
) -> str | None:
    """
    Persist a single conversation item from the relay.

    :param conversation_store: Store instance, or ``None`` to skip.
    :param session_id: Session/conversation identifier.
    :param item: The item to persist.
    :returns: Its persisted id, or None when persistence was unavailable.
    """
    if conversation_store is None:
        return None
    try:
        persisted = await asyncio.to_thread(
            conversation_store.append,
            session_id,
            [item],
        )
        return persisted[-1].id if persisted else None
    except Exception:  # noqa: BLE001
        _logger.exception(
            "Relay persist failed for session=%s",
            session_id,
            extra={"session_id": session_id},
        )


async def _relay_response_policy_deny_reason(
    conversation_store: ConversationStore,
    session_id: str,
    text: str,
    *,
    turn_final: bool,
) -> str | None:
    """
    Evaluate *text* against the session's OUTPUT (RESPONSE) phase policies.

    Runner-relayed (scaffold) harnesses never POST the assistant message
    back through ``POST /v1/sessions/{id}/events``, so the
    ``Phase.RESPONSE`` evaluator there is unreachable for them. The relay
    evaluates these policies at each nonempty text flush, including
    tool-call boundaries, before the segment becomes durable.

    Fails OPEN (returns ``None``) on any evaluation error, matching the LLM
    phases' advisory default: a policy-engine hiccup must not destroy the
    narration the user already watched.

    :param conversation_store: Store for the conversation/labels lookup.
    :param session_id: Session/conversation identifier.
    :param text: The joined assistant text segment about to persist.
    :param turn_final: Whether ``text`` ends a successfully completed turn.
        Forwarded as ``event["context"]["turn_final"]`` so completion
        policies can skip intermediate and unsuccessful-turn segments.
    :returns: The deny reason when an output policy DENYs, else ``None``.
    """
    from omnigent.runtime._globals import _agent_store

    if _agent_store is None:
        # Fail open, but loudly: a mis-initialized runtime would otherwise
        # silently disable RESPONSE-phase gating for every relayed session.
        _logger.warning(
            "Relay: agent store not initialized; skipping RESPONSE-phase "
            "policy evaluation for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return None
    try:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or conv.agent_id is None:
            return None
        body = SessionEventInput(
            type="message",
            data={
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            },
        )
        # The relay has no HTTP caller; the acting principal is the
        # turn-initiating human persisted at forward time (same label the
        # policy-evaluate route falls back to), so per-user policies gate
        # on the correct actor.
        turn_actor = (conv.labels or {}).get(_TURN_ACTOR_LABEL)
        verdict = await _evaluate_output_policy(
            session_id,
            conv,
            body,
            conversation_store,
            _agent_store,
            None,
            actor=_build_actor(turn_actor),
            turn_final=turn_final,
        )
    except Exception:  # noqa: BLE001 — fail open: output phases are advisory on error
        _logger.exception(
            "Relay: RESPONSE-phase policy evaluation failed for session=%s; "
            "persisting the text unmodified",
            session_id,
            extra={"session_id": session_id},
        )
        return None
    if verdict is None:
        return None
    return str(verdict.get("reason") or "Denied by policy")


async def _flush_relay_text(
    conversation_store: ConversationStore | None,
    session_id: str,
    text_acc: list[str],
    response_id: str | None,
    model_id: str | None,
    *,
    deny_reason: str | None = None,
    evaluate_response_phase: bool = False,
    turn_final: bool = False,
) -> str | None:
    """
    Persist buffered assistant text as a message item and clear the buffer.

    Scaffold harnesses (claude-sdk) stream text deltas with no per-message
    ``output_item.done``, so the relay buffers them. Flushing at each
    text→function_call boundary (not only at ``response.completed``) keeps
    the persisted transcript interleaved — ``[text, tool, text, tool]`` —
    instead of collapsing a turn's narration into one block after its tool
    calls (which renders tools-above-text + run-on text on reload).

    After a confirmed persist the item is also published to the live
    stream as ``response.output_item.done`` (mirroring the native path's
    :func:`_publish_external_conversation_item`). Live clients already
    rendered the text from the deltas; the publish delivers the
    store-assigned item id so they can stamp it onto the streamed block.
    Without it the rendered block stays id-less and every reconnect's
    itemId-keyed reconciliation splices the persisted copy in as a
    duplicate. Clients must dedupe this event by CONTENT, not by
    open-section state: at a mid-turn tool-call boundary the streamed
    text has already been closed/committed client-side (by the
    function_call item or interleaved reasoning) before this publish
    arrives. The web stamps the id onto the matching streamed
    ``text_done`` block in place (web ``chatStore.ts``
    ``pumpStreamEvents``); the TUI consumes a byte-equal committed
    segment (``_repl.py`` ``_TurnProseTracker``).

    The buffer and the in-flight replay are cleared ONLY after the append
    is confirmed: clearing first would let a reconnect during the persist
    ``await`` see neither the (not-yet-committed) message nor the replay,
    dropping the narration — and a swallowed append failure would lose it
    permanently. On failure the buffers are left intact so the text still
    replays and is retried at the next flush / ``response.completed``.

    On an OUTPUT-phase DENY the denied text must never become a durable
    assistant message. Two deny sources feed this (both persist the same
    ``[Denied by policy: ...]`` sentinel the ``_evaluate_output_policy``
    route path uses):

    - *deny_reason*: the ``PHASE_LLM_RESPONSE`` DENY the policy-evaluate
      route recorded for this session's in-flight turn — the harness only
      errors the turn after the text already streamed, so the relay is
      the last gate before the denied content persists.
    - *evaluate_response_phase*: evaluate the joined text against the
      spec's ``Phase.RESPONSE`` policies right here. Runner-relayed
      harnesses never POST the assistant message back through
      ``POST .../events``, so this flush is the only place the
      ``response`` phase can fire in this topology.

    :param conversation_store: Store to append to, or ``None`` to skip
        persistence (test parsing path).
    :param session_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param text_acc: Accumulated delta strings; cleared in place on success.
    :param response_id: Turn id so the segment groups with its tool calls.
    :param model_id: Assistant agent label for the message.
    :param deny_reason: When set, an output policy already denied this
        turn's assistant text; persist the deny sentinel instead of it.
    :param evaluate_response_phase: When ``True``, gate
        the text through the spec's RESPONSE-phase policies before
        persisting.
    :param turn_final: Whether this segment ends a successfully completed
        turn. Completion policies can use it to skip intermediate and
        unsuccessful-turn segments. Content policies should check every
        segment. Empty segments never invoke policies.
    """
    if not text_acc:
        return None
    text = normalized_assistant_text(text_acc)
    if not text:
        # Whitespace-only: nothing worth persisting. Drop it so it neither
        # accumulates into the next segment nor replays as an empty bubble.
        text_acc.clear()
        inflight_text.reset_text(session_id)
        return None
    if conversation_store is None:
        text_acc.clear()
        return None
    if deny_reason is None and evaluate_response_phase:
        deny_reason = await _relay_response_policy_deny_reason(
            conversation_store, session_id, text, turn_final=turn_final
        )
    if deny_reason is not None:
        # Substitute the sentinel for the denied content — same Option-B
        # shape as the ``_evaluate_output_policy`` route path, so follow-up
        # turns and the items API see a consistent deny record. Publish the
        # sentinel delta too: live clients already rendered the denied text
        # from the stream (that flash is the residual gap full buffering
        # would close), so without a visible sentinel the deny would only
        # be discoverable after a reload.
        text = deny_sentinel(deny_reason)
        # Commit the substitution into the retry buffer itself: a failed
        # persist below leaves ``text_acc`` for the next flush, and that
        # retry must carry the sentinel, never the denied content. Without
        # this, a RESPONSE-phase deny would be re-evaluated from scratch on
        # retry — and a stateful policy whose labels moved on the first
        # DENY could flip to ALLOW and leak the original text.
        text_acc[:] = [text]
        _publish_policy_deny(session_id, deny_reason)
    try:
        item = assistant_text_item(text, response_id, model_id)
        persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
    except Exception:  # noqa: BLE001
        # Keep text_acc + the in-flight buffer so the narration isn't lost:
        # it still replays on reconnect and is retried at the next flush.
        _logger.exception(
            "Relay: failed to persist assistant text segment for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return None
    # Confirmed persisted — now safe to clear. Synchronous (no await before
    # the next yield), so no reconnect observes the committed message and a
    # stale replay together.
    text_acc.clear()
    inflight_text.reset_text(session_id)
    # Publish the persisted item so live clients learn its store-assigned
    # id and stamp it onto the already-rendered streamed text (see the
    # docstring). Ordered before the boundary item / terminal event the
    # caller publishes next; clients match it back to the streamed text
    # by byte-equal content, not by open-section state.
    done_event = OutputItemDoneEvent(
        type="response.output_item.done",
        item=persisted[0].to_api_dict(),
    )
    session_stream.publish(session_id, done_event.model_dump())

    return persisted[-1].id if persisted else None


def _agent_provider_family(agent: Agent) -> str | None:
    """Return the provider family of an agent's harness, or ``None``.

    Loads the agent's spec to read its ``harness_kind`` and maps it to a
    provider family (``"anthropic"`` / ``"openai"``). Returns ``None`` when
    the bundle can't be loaded or the harness is unknown — callers treat
    ``None`` as "can't confirm same family".

    :param agent: The agent whose harness family to resolve.
    :returns: ``"anthropic"`` / ``"openai"``, else ``None``.
    """
    from omnigent.onboarding.provider_config import provider_family_for_harness

    try:
        spec = (
            get_agent_cache()
            .load(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
            .spec
        )
    except Exception:  # noqa: BLE001
        return None
    return provider_family_for_harness(spec.executor.harness_kind)


def _same_provider_family(*args: Any, **kwargs: Any) -> bool:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._same_provider_family(*args, **kwargs)


def _same_provider_family_impl(a: Agent, b: Agent) -> bool:
    """Return whether two agents share a (known) provider family.

    ``False`` when either family is undeterminable, so a fork that can't
    confirm both agents speak the same provider resets model settings and
    skips resuming the source's native session (the runner rebuilds the
    native transcript from Omnigent items instead).

    :param a: First agent (e.g. the fork source's agent).
    :param b: Second agent (e.g. the switch target).
    :returns: ``True`` when both resolve to the same non-``None`` family.
    """
    family_a = _agent_provider_family(a)
    return family_a is not None and family_a == _agent_provider_family(b)


def _agent_is_native(*args: Any, **kwargs: Any) -> bool:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._agent_is_native(*args, **kwargs)


def _agent_is_native_impl(agent: Agent) -> bool:
    """Return whether an agent runs a native CLI harness.

    Loads the agent's spec to read its ``harness_kind``. Native targets run
    a vendor TUI in a terminal (claude-native / codex-native / pi-native /
    cursor-native). This is broader than "can replay fork history" — every
    native harness except cursor-native carries the session-file-rebuild path;
    use ``_agent_carries_native_fork_history`` for that narrower gate. Returns
    ``False`` when the bundle can't be loaded (treated as non-native).

    :param agent: The agent whose harness to classify.
    :returns: ``True`` for a native CLI harness, else ``False``.
    """
    from omnigent.harness_aliases import is_native_harness

    try:
        spec = (
            get_agent_cache()
            .load(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
            .spec
        )
    except Exception:  # noqa: BLE001
        return False
    return is_native_harness(spec.executor.harness_kind)


def _agent_carries_native_fork_history(*args: Any, **kwargs: Any) -> bool:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._agent_carries_native_fork_history(*args, **kwargs)


def _agent_carries_native_fork_history_impl(agent: Agent) -> bool:
    """Return whether *agent*'s native harness rebuilds a fork's transcript.

    claude-native / codex-native / pi-native each record a resumable native
    session file that the runner rebuilds from the copied Omnigent items on
    fork/resume, so a fork bound to one of them carries prior history into the
    native CLI. Used by fork. cursor-native is a native
    CLI but has no resumable session file to rebuild; it carries fork history a
    different way (a text preamble, fork-only — see
    :func:`_agent_carries_cursor_fork_history`), so stamping
    ``carry_history_into_native`` for it here would be a false promise. Returns
    ``False`` when the bundle can't be loaded (treated as non-carrying).

    :param agent: The agent whose harness to classify.
    :returns: ``True`` only for transcript-rebuild native harnesses.
    """
    return _agent_canonical_harness(agent) in _FORK_HISTORY_NATIVE_HARNESSES


def _agent_carries_cursor_fork_history(agent: Agent) -> bool:
    """Return whether *agent*'s native harness carries FORK history via preamble.

    Cursor's conversation is server-backed and opencode keeps one store per
    conversation, so neither can seed a local store for a rebuilt resume; the
    runner replays prior turns as a text preamble on the fork (opencode first
    tries a native fork of the source session). Fork-only — switch-agent does
    not call this, so switching into one still launches fresh. Returns
    ``False`` when the bundle can't be loaded.

    :param agent: The agent whose harness to classify.
    :returns: ``True`` for the cursor-native / opencode-native harnesses.
    """
    return _agent_canonical_harness(agent) in _CURSOR_FORK_HISTORY_HARNESSES


def _agent_forks_opencode_native_session(agent: Agent) -> bool:
    """Return whether *agent* runs opencode-native, which can fork the source natively.

    :param agent: The fork target agent.
    :returns: ``True`` when the target harness is ``opencode-native``.
    """
    return _agent_canonical_harness(agent) == "opencode-native"


def _agent_canonical_harness(agent: Agent) -> str | None:
    """Return *agent*'s canonical harness name, or ``None`` when its bundle can't load.

    Only operator-authored bundles expand ``${VAR}`` against the server env.

    :param agent: The agent whose harness to classify.
    :returns: Canonical harness, e.g. ``"opencode-native"``.
    """
    from omnigent.harness_aliases import canonicalize_harness

    try:
        spec = (
            get_agent_cache()
            .load(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
            .spec
        )
    except Exception:  # noqa: BLE001
        return None
    return canonicalize_harness(spec.executor.harness_kind)


def _filesystem_attachment_in_history(
    session_id: str,
    conversation_store: ConversationStore,
    file_store: FileStore | None,
    *,
    up_to_response_id: str | None = None,
    before_item_id: str | None = None,
    content: Sequence[dict[str, Any]] = (),
) -> str | None:
    """Find a retained attachment requiring filesystem tools, using its stored name.

    :param session_id: Source session whose history will be retained.
    :param conversation_store: Store containing the ordered source history.
    :param file_store: Store containing authoritative attachment filenames.
    :param up_to_response_id: Inclusive fork cutoff, or all history when absent.
    :param before_item_id: Exclusive cutoff: only the items before this one
        are retained, e.g. ``"msg_abc"``.
    :param content: Additional incoming message blocks to check before stored history.
    :returns: A referenced filesystem attachment's name, or ``None``.
    """
    from omnigent.inner.native_attachments import uses_filesystem_delivery

    if file_store is None:
        return None
    filenames: dict[str, str] = {}
    files_after: str | None = None
    while True:
        files_page = file_store.list(session_id, limit=1000, after=files_after, order="asc")
        for stored_file in files_page.data:
            if uses_filesystem_delivery(stored_file.filename, stored_file.source_metadata):
                filenames[stored_file.id] = stored_file.filename
        if not files_page.has_more or not files_page.data:
            break
        files_after = files_page.last_id
    if not filenames:
        return None

    for block in content:
        file_id = block.get("file_id")
        if isinstance(file_id, str) and file_id in filenames:
            return filenames[file_id]

    # Descending order finds the last item of the cutoff response first,
    # matching the fork store's inclusive position cutoff.
    retained = up_to_response_id is None and before_item_id is None
    items_after: str | None = None
    while True:
        # A fork cutoff can land on any item. Once inside the retained
        # history, only messages can reference the files we check here.
        page = conversation_store.list_items(
            session_id,
            limit=1000,
            after=items_after,
            order="desc",
            type="message" if retained else None,
        )
        for item in page.data:
            if item.response_id == up_to_response_id:
                retained = True
            if before_item_id is not None and item.id == before_item_id:
                retained = True
                continue
            if not retained or not isinstance(item.data, MessageData):
                continue
            for block in item.data.content:
                file_id = block.get("file_id")
                if isinstance(file_id, str) and file_id in filenames:
                    return filenames[file_id]
        if not page.has_more or not page.data:
            return None
        items_after = page.last_id


def _native_coding_agent_for_agent(agent: Agent) -> NativeCodingAgent | None:
    """
    Return native coding-agent metadata for an agent's harness.

    :param agent: The agent whose bundle should be inspected.
    :returns: Registry metadata for the native TUI harness, or ``None``.
    """
    try:
        spec = (
            get_agent_cache()
            .load(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
            .spec
        )
    except Exception:  # noqa: BLE001
        return None
    return native_coding_agent_for_harness(spec.executor.harness_kind)


def _presentation_labels_for_agent(*args: Any, **kwargs: Any) -> dict[str, str]:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._presentation_labels_for_agent(*args, **kwargs)


def _presentation_labels_for_agent_impl(agent: Agent) -> dict[str, str]:
    """Return the Web UI presentation labels for an agent's harness.

    A native-CLI agent runs **terminal-first** (the inline terminal is the
    main view), gated on ``omnigent.ui == "terminal"`` plus the matching
    ``omnigent.wrapper`` value; an SDK agent runs as plain chat (no such
    labels). Used by the fork route so a switched clone's UI mode matches
    the TARGET harness instead of inheriting the source's — otherwise an SDK
    clone of a claude-native session renders a stale interactive terminal.

    :param agent: The agent the fork will bind.
    :returns: ``{ui: terminal, wrapper: <value>}`` for a native agent, or
        ``{}`` for an SDK agent / undeterminable family (chat mode).
    """
    native_agent = _native_coding_agent_for_agent(agent)
    return native_agent.presentation_labels if native_agent is not None else {}


def _load_agent_spec_for_session(*args: Any, **kwargs: Any) -> AgentSpec | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._load_agent_spec_for_session(*args, **kwargs)


def _load_agent_spec_for_session_impl(
    conv: Conversation,
    agent_store: AgentStore,
    agent: Agent | None = None,
    *,
    agent_cache: AgentCache | None = None,
) -> AgentSpec | None:
    # Split from _build_policy_engine_from_spec so callers can skip engine
    # construction when no policy could fire; both halves run in to_thread.
    # A caller already holding conv's agent row passes it to skip the store read.
    if conv.agent_id is None:
        return None
    if agent is None or agent.id != conv.agent_id:
        agent = agent_store.get(conv.agent_id)
    if agent is None:
        return None
    if agent_cache is None:
        agent_cache = cast(AgentCache, get_agent_cache())
    spec = agent_cache.load(
        agent.id,
        agent.bundle_location,
        expand_env=agent.operator_authored,
    ).spec

    from omnigent.mcp_selection import selected_mcp_spec

    return selected_mcp_spec(spec, conv.labels)


def _build_policy_engine_from_spec(*args: Any, **kwargs: Any) -> PolicyEngine:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return _facade._build_policy_engine_from_spec(*args, **kwargs)


def _build_policy_engine_from_spec_impl(
    spec: AgentSpec,
    session_id: str,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
) -> PolicyEngine:
    """Build an engine for *spec*, reusing a conversation row when held.

    Every caller of this wrapper already loaded the conversation to
    resolve *spec*; passing it lets the builder skip its own read. Only
    the row's immutable identity is reused — the builder re-derives
    labels, session_state and model from a fresh read (see
    :func:`build_policy_engine`).
    """
    caps = get_caps()
    host_connection = (
        caps.policy_llm_connection_factory() if caps.policy_llm_connection_factory else None
    )
    return build_policy_engine(
        spec=spec,
        conversation_id=session_id,
        conversation_store=conversation_store,
        conversation=conversation,
        # The spec was resolved from this row's agent binding; the builder
        # confirms it against its own fresh read and fails closed if the
        # binding changed in between.
        expected_agent_id=conversation.agent_id if conversation is not None else None,
        default_policies=caps.default_policies,
        policy_store=get_policy_store(),
        server_llm=caps.llm,
        host_connection=host_connection,
    )


async def _apply_pending_policy_ask_writes(
    session_id: str,
    conv: Conversation,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    data: dict[str, Any],
) -> None:
    """
    Apply (or drop) policy writes stashed for a relay tool-call ASK.

    Called when an ``approval`` verdict resolves a runner-owned policy
    elicitation (both approval entry points — the ``approval`` event and the
    resolve URL — route here via their callers). On ``accept`` the deciding
    policy's stashed ``state_updates`` / ``set_labels`` are persisted by a
    freshly built engine — exactly what the native ``_hold_native_ask_gate``
    path does inline. On any other verdict (decline / cancel / missing) they
    are dropped (POLICIES.md §7.2: a denied ASK leaves no trace). No-op when
    the elicitation has no stashed writes (the common case — most ASKs and
    all non-policy elicitations).

    :param session_id: Session id that owns the elicitation, e.g.
        ``"conv_abc123"``.
    :param conv: The session conversation, for the agent / spec lookup.
    :param conversation_store: Store the engine persists session state to.
    :param agent_store: Store for the agent spec lookup.
    :param data: The approval payload, carrying ``elicitation_id`` and the
        verdict ``action`` (e.g. ``{"elicitation_id": "elicit_x",
        "action": "accept"}``).
    :returns: None.
    """
    elicitation_id = data.get("elicitation_id", "")
    pending = _pending_policy_ask_writes.get(elicitation_id)
    if pending is None:
        return
    if pending.from_mcp:
        # MCP entries: the retry path (POST /mcp with requestState)
        # pops and applies the writes itself. Applying here too would
        # double-apply non-idempotent ops (e.g. INCREMENT state
        # updates for cost-budget counters). Leave the entry for the
        # retry path (it owns cleanup), dropping it only on decline.
        if data.get("action") != "accept":
            # Declined — remove the stashed writes (POLICIES.md §7.2:
            # a denied ASK leaves no trace).
            _pending_policy_ask_writes.pop(elicitation_id, None)
        return
    # Non-MCP relay path: claim the entry atomically (no await between
    # the get above and this pop, so duplicate verdicts — a client
    # transport retry racing its original POST, or a second client —
    # can never both apply the same non-idempotent writes).
    pending = _pending_policy_ask_writes.pop(elicitation_id, None)
    if pending is None:
        # A concurrent duplicate verdict already claimed the writes.
        return
    if data.get("action") != "accept":
        # Declined — the claim already removed the stashed writes
        # (POLICIES.md §7.2: a denied ASK leaves no trace).
        return
    # Resolve the agent spec + build the engine off the event loop: the
    # lookup, cold-cache bundle fetch, and engine construction are all
    # blocking DB/IO.
    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
    if spec is None:
        return
    try:
        engine = await asyncio.to_thread(
            _build_policy_engine_from_spec, spec, session_id, conversation_store, conv
        )
    except BaseException:
        # A raise here (e.g. a concurrent agent rebind) must not lose the
        # approved writes with no retry possible — restore the claim.
        _pending_policy_ask_writes.setdefault(elicitation_id, pending)
        raise
    # The label/state writes hit the DB synchronously too — keep them
    # off the loop.
    if pending.set_labels:
        await asyncio.to_thread(engine.apply_label_writes, pending.set_labels)
    if pending.state_updates:
        with contextlib.suppress(ConversationNotFoundError):
            await asyncio.to_thread(
                engine.apply_state_updates, pending.state_updates, approved=True
            )


def _build_actor(user_id: str | None) -> dict[str, str] | None:
    """
    Build the ``actor`` dict for :class:`EvaluationContext`.

    Returns ``{"run_as": user_id}`` when the authenticated user is
    known, ``None`` otherwise (tests, legacy callers without auth).

    :param user_id: Authenticated user email from the request,
        e.g. ``"alice@example.com"``. ``None`` when auth is
        disabled or the caller is unauthenticated.
    :returns: Actor dict or ``None``.
    """
    if user_id is None:
        return None
    return {"run_as": user_id}


# Tool calls whose forwarded session cwd reaches the policies, for worktree_guard.
CWD_PLACED_TOOLS = frozenset({"apply_patch", "write_text_file"})

# Decode argument strings up to 64 KiB only; longer ones reach policies as ``{"input": ...}``.
_TOOL_ARGUMENT_DECODE_MAX_CHARS = 64 * 1024


def _build_evaluation_context(
    phase: Phase,
    data: dict[str, Any] | str,
    event: dict[str, Any],
    *,
    actor: dict[str, str] | None = None,
) -> EvaluationContext:
    """
    Build an :class:`EvaluationContext` from a proto-style event dict.

    Maps the proto ``Event.data`` shape to the internal convention:

    - ``TOOL_CALL``: ``content = {"name": name, "arguments": args}``,
      ``tool_name = name``.
    - ``TOOL_RESULT``: ``content = {"result": result_str}``, plus
      ``"is_error": True`` when the producer reported the call failed,
      ``tool_name`` from ``request_data.name``,
      ``request_data`` from the event's ``request_data`` field.
    - ``REQUEST`` / ``RESPONSE``: ``content = str(data)``.

    :param phase: Internal phase enum.
    :param data: ``event.data`` dict from the proto request.
    :param event: Full event dict (for ``request_data``, ``context``).
    :param actor: Authenticated principal, e.g.
        ``{"run_as": "alice@example.com"}``. ``None`` when
        identity is unknown.
    :returns: Ready-to-evaluate context.
    """
    # A native hook may stamp the session's live model into the event context
    # (e.g. the codex hook reads it from ``config.toml`` at gate time — the
    # source of truth for an in-TUI ``/model`` selection). When present, this
    # wins over the engine's server-resolved model (see
    # ``PolicyEngine._inject_model``); ``None`` falls back to that resolution.
    raw_context_value = event.get("context")
    raw_context = raw_context_value if isinstance(raw_context_value, dict) else {}
    supplied_model = raw_context.get("model")
    hook_model = supplied_model if isinstance(supplied_model, str) and supplied_model else None
    # The harness, when a native hook stamped it (e.g. the codex hook), so
    # policies can tailor messages to the session's model-switch surface
    # (codex-native is terminal-only). Carried through unchanged — the engine
    # neither resolves nor overrides it.
    supplied_harness = raw_context.get("harness")
    hook_harness = (
        supplied_harness if isinstance(supplied_harness, str) and supplied_harness else None
    )
    structured_data = data if isinstance(data, dict) else {}
    if phase == Phase.TOOL_CALL:
        raw_tool_name = structured_data.get("name")
        tool_name = raw_tool_name if isinstance(raw_tool_name, str) else ""
        raw_args = structured_data.get("arguments")
        # String arguments are kept, so a freeform tool's input (Codex's apply_patch
        # text) still reaches the policies, with the forwarded session cwd.
        args = raw_args if isinstance(raw_args, dict) else {}
        if isinstance(raw_args, str) and len(raw_args) <= _TOOL_ARGUMENT_DECODE_MAX_CHARS:
            try:
                decoded = json.loads(raw_args)
            except (ValueError, RecursionError):
                decoded = None
            args = decoded if isinstance(decoded, dict) else {"input": raw_args}
        elif isinstance(raw_args, str):
            args = {"input": raw_args}
        tool_call_content: dict[str, Any] = {"name": tool_name, "arguments": args}
        raw_cwd = structured_data.get("cwd")
        # Only the write tools whose absolute paths worktree_guard places get it, so
        # policies that read every event's data (the prompt classifier) see no new field.
        if isinstance(raw_cwd, str) and raw_cwd and tool_name in CWD_PLACED_TOOLS:
            tool_call_content["cwd"] = raw_cwd
        return EvaluationContext(
            phase=phase,
            content=tool_call_content,
            tool_name=tool_name or None,
            actor=actor,
            model=hook_model,
            harness=hook_harness,
        )
    if phase == Phase.TOOL_RESULT:
        tool_result = structured_data.get("result", "")
        raw_request_data = event.get("request_data")
        request_data = raw_request_data if isinstance(raw_request_data, dict) else None
        result_tool_name = None
        if request_data is not None:
            raw_tool_name = request_data.get("name")
            result_tool_name = raw_tool_name if isinstance(raw_tool_name, str) else None
        result_content: dict[str, Any] = {
            "result": tool_result if isinstance(tool_result, str) else json.dumps(tool_result),
        }
        if structured_data.get("is_error") is True:
            result_content["is_error"] = True
        return EvaluationContext(
            phase=phase,
            content=result_content,
            tool_name=result_tool_name,
            request_data=request_data,
            actor=actor,
            model=hook_model,
            harness=hook_harness,
        )
    # LLM_REQUEST / LLM_RESPONSE — content is the full request/response dict.
    if phase in (Phase.LLM_REQUEST, Phase.LLM_RESPONSE):
        return EvaluationContext(
            phase=phase,
            content=data,
            actor=actor,
            model=hook_model,
            harness=hook_harness,
        )
    # REQUEST / RESPONSE — content is the user/assistant text. The wire ``data``
    # is a dict for every current first-party producer (``{"text"|"content":
    # ...}``, including OpenCode's plugin, which sends ``{"text": ...}``), but
    # a bare string is still accepted for ``PHASE_REQUEST`` for compatibility
    # with older or third-party callers that send the prompt text directly.
    # Accept both, and NEVER raise here: a crash 500s the evaluate endpoint,
    # which silently fails the request/result gate OPEN (the exact symptom
    # that let cost-over-budget terminal prompts through).
    if isinstance(data, str):
        text = data
    elif isinstance(data, dict):
        text = data.get("text") or data.get("content") or str(data)
    else:
        text = str(data)
    text_str = text if isinstance(text, str) else json.dumps(text)
    # REQUEST content is the structured dict ({"user_content", "attachments"}) so
    # every request reaches policies in one shape, whatever the entry point. This
    # native/terminal path carries no uploads, so ``attachments`` is always empty;
    # the web input gate (_evaluate_input_policy) is what populates it. RESPONSE
    # stays a plain string — attachments are an input-only concern.
    request_or_response_content: Any = (
        {"user_content": text_str, "attachments": []} if phase == Phase.REQUEST else text_str
    )
    return EvaluationContext(
        phase=phase,
        content=request_or_response_content,
        actor=actor,
        model=hook_model,
        harness=hook_harness,
    )


def _extract_user_text_from_event(body: SessionEventInput) -> str:
    """
    Extract concatenated text from a user message event body.

    Mirrors the logic in ``workflow._extract_user_text`` but
    operates on the raw ``SessionEventInput.data`` dict rather
    than a parsed ``MessageData`` object.

    :param body: The validated ``message`` event with
        ``role: "user"``.
    :returns: Joined text from ``input_text`` / ``text`` content
        blocks. Empty string if no text blocks found.
    """
    content = body.data.get("content") or []
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            text = block.get("text") or block.get("input_text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _publish_policy_deny(session_id: str, reason: str) -> None:
    """
    Publish the ``[Denied by policy: ...]`` sentinel on the session stream.

    The sentinel text is a load-bearing contract (the REPL renders it, e2e
    tests assert it, and native harnesses relay it to the model), so it is
    always carried in a ``response.output_text.delta``.

    Input DENY callers also persist the same sentinel as an assistant
    conversation item. This stream publish remains separate so live clients
    still get immediate feedback before the handler returns. Stamping a unique
    ``message_id`` (matching how live streaming text is tagged) routes the
    delta through the web's live-preview path, where it folds into a single
    ``live:<id>`` block rather than a response-scoped stray bubble.

    Safe for the other consumers: the REPL converts any ``output_text.delta``
    to a ``TextDelta`` regardless of ``message_id``; the ``/v1/responses`` API
    surfaces the deny via input-deny synthesis (not session-stream deltas);
    and the only ``message_id``-gated accumulator (``_relay_runner_stream``)
    reads runner-relayed deltas, never this server-published one.

    :param session_id: Session/conversation identifier.
    :param reason: Human-readable deny reason from the policy verdict.
    """
    session_stream.publish(
        session_id,
        {
            "type": "response.output_text.delta",
            "delta": deny_sentinel(reason),
            # Unique per deny so two separate denials don't fold into one
            # block; a single delta carries the whole sentinel, so index 0.
            "message_id": f"deny_{secrets.token_hex(8)}",
            "index": 0,
        },
    )


def _publish_input_deny_terminal(session_id: str, conv: Conversation, reason: str) -> None:
    """
    Publish a terminal ``response.completed`` for an INPUT-phase DENY.

    The short-circuit never forwards to a runner, so no runner-relayed
    terminal ``response.*`` event is emitted. SSE consumers that drive a
    turn off the live-tail (the headless ``-p`` client,
    :class:`omnigent_client.SessionsChat.send`) iterate until a
    turn-terminal event arrives and would otherwise block forever. The
    output carries the same sentinel text so the terminal-snapshot fallback
    also surfaces the deny.

    :param session_id: Session/conversation identifier.
    :param conv: Conversation whose agent/model name tags the response.
    :param reason: Human-readable deny reason from the policy verdict.
    """
    sentinel = deny_sentinel(reason)
    response = ResponseObject(
        id=f"deny_{secrets.token_hex(8)}",
        status="completed",
        model=conv.agent_id or "policy",
        created_at=int(time.time()),
        completed_at=int(time.time()),
        output=[
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": sentinel}],
            }
        ],
    )
    session_stream.publish(
        session_id,
        CompletedEvent(type="response.completed", response=response).model_dump(exclude_none=True),
    )


async def _persist_policy_deny_sentinel(
    session_id: str,
    conv: Conversation,
    reason: str,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
) -> None:
    """
    Persist the ``[Denied by policy: ...]`` sentinel as assistant history.

    INPUT policy DENY returns synchronously and never forwards the user turn
    to a runner, so no downstream stream relay can append the assistant-side
    deny marker. Persisting the same assistant message shape used by OUTPUT
    policy DENY keeps follow-up turns and the items API consistent with the
    streamed deny users already see.

    After persisting, publish the committed item as a
    ``response.output_item.done`` — the same commit event a streamed
    assistant message emits (see :func:`_flush_relay_text`). Without it the
    live deny only exists as the ``_publish_policy_deny`` sentinel delta,
    which the web folds into a provisional ``live:`` preview block that the
    terminal ``response.completed`` sweeps; the deny then reappeared only
    after a refresh re-hydrated the persisted item. Emitting the commit event
    lets the web reconcile the preview into a durable, itemId-keyed block that
    survives the sweep, a reconnect, and a refresh alike.

    :param session_id: Session/conversation identifier.
    :param conv: Conversation whose agent/model name tags the message.
    :param reason: Human-readable deny reason from the policy verdict.
    :param conversation_store: Store for item persistence.
    :param agent_store: Store used to resolve the agent's display name.
    """
    import uuid

    sentinel = deny_sentinel(reason)
    agent = await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
    agent_name = agent.name if agent is not None else conv.agent_id or "policy"
    item = NewConversationItem(
        type="message",
        response_id=f"deny_{uuid.uuid4().hex}",
        data=parse_item_data(
            "message",
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": sentinel}],
                "agent": agent_name,
            },
        ),
    )
    persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
    if persisted:
        done_event = OutputItemDoneEvent(
            type="response.output_item.done",
            item=persisted[0].to_api_dict(),
        )
        session_stream.publish(session_id, done_event.model_dump())


def _extract_assistant_text_from_event(body: SessionEventInput) -> str:
    """
    Extract concatenated text from an assistant message event.

    Mirrors :func:`_extract_user_text_from_event` but for
    assistant messages. Content blocks use ``"text"`` (not
    ``"input_text"``).

    :param body: The validated ``message`` event with
        ``role: "assistant"``.
    :returns: Joined text from content blocks. Empty string if
        no text blocks found.
    """
    content = body.data.get("content") or []
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _replace_text_in_message_body(
    body: SessionEventInput,
    replacement: str,
) -> SessionEventInput:
    """
    Return a copy of the message body with all text content
    blocks replaced by *replacement*.

    Used by OUTPUT policy DENY to substitute the deny sentinel
    into the persisted message while preserving non-text content
    blocks (images, etc.) and all other body fields.

    :param body: The original assistant message event.
    :param replacement: The deny sentinel text,
        e.g. ``"[Denied by policy: harmful content]"``.
    :returns: A new body with text blocks replaced.
    """
    content = body.data.get("content") or []
    new_content: list[dict[str, Any]] = []
    replaced = False
    for block in content:
        if isinstance(block, dict) and "text" in block:
            if not replaced:
                new_content.append({"type": "output_text", "text": replacement})
                replaced = True
        else:
            new_content.append(block)
    if not replaced:
        new_content.append({"type": "output_text", "text": replacement})
    new_data = {**body.data, "content": new_content}
    return type(body)(type=body.type, data=new_data)


async def _evaluate_output_policy(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    _runner_router: RunnerRouter | None,
    *,
    actor: dict[str, str] | None = None,
    turn_final: bool | None = None,
) -> dict[str, Any] | None:
    """
    Evaluate an assistant message against OUTPUT phase policies.

    Pure evaluation — does NOT persist the event. Returns
    ``None`` on ALLOW. On DENY, returns a verdict dict with
    ``_denied_body`` — the caller should persist this modified
    body (text replaced with deny sentinel) instead of the
    original.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: The session's :class:`Conversation` entity.
    :param body: The validated ``message`` event.
    :param conversation_store: Store for label state.
    :param agent_store: Store for agent spec lookups.
    :param runner_router: Unused, kept for signature
        consistency.
    :param actor: Authenticated principal, e.g.
        ``{"run_as": "alice@example.com"}``. ``None`` when
        identity is unknown.
    :param turn_final: Whether this segment ends a successfully completed
        turn. The relay passes ``False`` for intermediate or unsuccessful
        segments. ``None`` when the calling path doesn't distinguish.
    :returns: ``None`` on ALLOW (fall through). Verdict dict
        with ``_denied_body`` on DENY.
    """

    assistant_text = _extract_assistant_text_from_event(body)
    if not assistant_text:
        return None

    # Resolve the agent spec off the event loop (blocking DB + cold-cache
    # bundle fetch). Spec only, so the cheap skip check below runs before
    # the more expensive engine build.
    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
    if spec is None:
        return None
    if not spec.guardrails and not get_caps().default_policies and get_policy_store() is None:
        return None

    engine = await asyncio.to_thread(
        _build_policy_engine_from_spec, spec, session_id, conversation_store, conv
    )
    ctx = EvaluationContext(
        phase=Phase.RESPONSE,
        content=assistant_text,
        tool_name=None,
        actor=actor,
        turn_final=turn_final,
    )
    result = await engine.evaluate(ctx)

    if result.action == PolicyAction.ALLOW:
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        return None

    # DENY — build the denied body with sentinel text.
    # The caller persists this modified body instead of the
    # original (Option B).
    if result.set_labels:
        await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
    reason = result.denial_reason
    sentinel = deny_sentinel(reason)
    denied_body = _replace_text_in_message_body(body, sentinel)
    return {
        "verdict": "deny",
        "reason": reason,
        "_denied_body": denied_body,
    }


async def _stream_live_events(
    request: Request,
    session_id: str,
    on_subscribed: Callable[[], Awaitable[Iterable[dict[str, Any]]]] | None = None,
    viewer_user_id: str | None = None,
    viewer_idle: bool = False,
    presence_root_id: str | None = None,
    viewer_owns_session: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
    """
    Yield SSE-formatted events from the conversation's live stream.

    Events are delivered live from the moment :func:`session_stream.subscribe`
    is invoked forward — there is no buffer and no replay. Events
    published before this generator subscribed are lost; clients
    reconcile pre-subscribe state via the snapshot endpoint
    (``GET /v1/sessions/{id}``) and dedupe by item id.

    An intentional session close emits ``[DONE]``. Server shutdown and
    subscriber overflow instead end without it so clients reconnect and
    reconcile from the persisted snapshot after the server returns.

    ``finally`` is cleanup-only (presence deregistration): yielding
    from ``finally`` during client ``aclose`` / ``GeneratorExit``
    raises ``RuntimeError: async generator ignored GeneratorExit``.
    The subscribe iterator is wrapped in ``contextlib.aclosing`` so
    outer ``aclose`` tears down the pub-sub subscriber slot
    immediately (a bare ``async for`` would defer that to GC).

    Each emitted dict is validated against
    :data:`ServerStreamEvent` at the wire boundary so a runtime
    that publishes an unmodelled ``type`` fails loud rather than
    serializing an unknown event verbatim.

    The subscribe call passes a ``ready_event`` heartbeat plus
    ``heartbeat_interval_s``. The ready heartbeat is yielded
    immediately after the live-tail subscriber slot is registered,
    before any snapshot hook runs, so clients can wait for a
    concrete subscription acknowledgment before posting a fast
    one-shot turn. The interval heartbeat keeps an idle stream
    emitting ``session.heartbeat`` events on a fixed cadence (see
    :data:`_SESSION_STREAM_HEARTBEAT_INTERVAL_S`). Without that,
    a stream that sits between turns has nothing crossing the wire;
    the client's SSE read-timeout and the server's disconnect
    detection both lag for minutes after a half-open socket forms
    (e.g. after a laptop sleep). The heartbeat gives both sides a
    regular byte to fire against.

    A client disconnect ends the stream without a per-event check:
    ``StreamingResponse`` cancels this generator when the ASGI server
    reports ``http.disconnect``, or when a send to the gone client
    fails, whether or not events are flowing.

    :param request: The FastAPI request, used to authorize
        child-session events.
    :param session_id: Session/conversation identifier whose stream
        to subscribe to, e.g. ``"conv_abc123"``.
    :param on_subscribed: Optional snapshot-on-connect hook forwarded to
        :func:`session_stream.subscribe`; its events are yielded ahead of
        the live tail so a fresh client sees current resource state
        without polling. ``None`` (default) keeps the pure live-tail
        shape used by callers that reconcile via the snapshot endpoint.
    :param viewer_user_id: Authenticated identity to register in the
        session's presence registry for this stream's lifetime, e.g.
        ``"alice@example.com"``. ``None`` (default, and the reserved
        single-user sentinel mapped via ``attribution_user``) skips
        presence tracking entirely.
    :param viewer_idle: The viewer's connect-time idle flag (tab
        backgrounded), from the route's ``idle`` query param. Ignored
        when *viewer_user_id* is ``None``.
    :param presence_root_id: Root conversation of the streamed
        session's tree (its ``root_conversation_id``), e.g.
        ``"conv_root123"``. Presence is scoped to the tree's root so
        viewers of different agents/sub-agents in one session see
        each other. Required when *viewer_user_id* is set; ignored
        otherwise.
    :param viewer_owns_session: Whether this viewer owns the session, asked at most
        once, when a browser action names its bound desktop. Only the owner sees that
        device; ``None`` shows it to no one.
    :returns: An async iterator of SSE message strings.
    :raises ValueError: If *viewer_user_id* is set without
        *presence_root_id* — a per-conversation presence scope would
        silently split a session's viewers per agent.
    """
    # Presence registers before the subscribe loop: the join broadcast
    # fans out to ALREADY-subscribed co-viewers, while this stream
    # learns the full list (self included) from the snapshot-on-connect
    # presence event — full-state events make that ordering race benign.
    presence_token: str | None = None
    if viewer_user_id is not None:
        if presence_root_id is None:
            raise ValueError("presence_root_id is required when viewer_user_id is set")
        presence_token = presence.connect(
            presence_root_id, session_id, viewer_user_id, viewer_idle
        )
    owns_session: bool | None = None
    try:
        # ``aclosing`` propagates outer ``aclose`` into ``subscribe``;
        # a bare ``async for`` would leave the subscriber slot until GC.
        async with contextlib.aclosing(
            session_stream.subscribe(
                session_id,
                heartbeat_interval_s=_SESSION_STREAM_HEARTBEAT_INTERVAL_S,
                ready_event={"type": "session.heartbeat"},
                # In-flight text replay must be captured synchronously at slot
                # registration (before ``ready_event`` suspends), not in the
                # async ``on_subscribed`` hook, or window deltas double-render.
                # Resource state stays in ``on_subscribed`` — it needs
                # awaits and is not dedup-sensitive.
                pre_ready_snapshot=lambda: inflight_text.snapshot_for(session_id),
                on_subscribed=on_subscribed,
            )
        ) as live_events:
            async for event in live_events:
                event_type = event.get("type")
                if not isinstance(event_type, str):
                    raise ValueError(
                        f"session stream event missing string ``type`` field: {event!r}",
                    )
                # Validated and encoded once per published event, then shared
                # by every viewer of the session.
                wire = _shared_sse_encodings.encode(event, event_type)
                if event_type == "browser.action_request" and event.get("bound_device"):
                    if owns_session is None:
                        owns_session = viewer_owns_session is not None and (
                            await viewer_owns_session()
                        )
                    if not owns_session:
                        # A read-only viewer or an editor doesn't learn the owner's device.
                        wire = _shared_sse_encodings.encode(
                            event, event_type, without_bound_device=True
                        )
                if event_type == "session.child_session.updated":
                    try:
                        await require_session_scope(
                            request, event["child_session_id"], "read", fresh_source=True
                        )
                    except OmnigentError as error:
                        if error.code == ErrorCode.NOT_FOUND:
                            continue
                        raise
                yield wire
    except session_stream.SubscriberOverflowError:
        _logger.warning(
            "session stream subscriber overflowed for %s; closing for snapshot reconnect",
            session_id,
            extra={"session_id": session_id},
        )
    else:
        # Server restart is a transport drop, not a permanent session close.
        # Never yield from finally: aclose / GeneratorExit cannot accept a yield.
        if not shutdown_state.server_shutting_down():
            yield "data: [DONE]\n\n"
    finally:
        # The non-None checks besides presence_token's are type
        # narrowing only: a minted token implies both were set above.
        if (
            presence_token is not None
            and viewer_user_id is not None
            and presence_root_id is not None
        ):
            presence.disconnect(presence_root_id, viewer_user_id, presence_token)


def _validated_cost_control_mode_override(value: str | None) -> str | None:
    """
    Validate a caller-supplied per-session cost-control switch.

    :param value: The candidate value, e.g. ``"on"``, or ``None``
        when the caller did not set / wants to clear the override.
    :returns: The value unchanged when valid, or ``None``.
    :raises OmnigentError: 400 (``invalid_input``) when *value* is
        anything other than ``"on"``, ``"off"``, or ``None``.
    """
    if value is None or value in COST_CONTROL_OVERRIDE_VALUES:
        return value
    raise OmnigentError(
        f"invalid cost_control_mode_override: {value!r} (expected 'on', 'off', or null to clear)",
        code=ErrorCode.INVALID_INPUT,
    )


def _validated_subagent_routing_override(value: str | None) -> str | None:
    """
    Validate a caller-supplied per-session subagent-routing switch.

    Two-state: ``"on"`` routes subagent spawns and ``"off"`` / unset both
    read as Default. ``None`` from a PATCH clears the stored value, which
    lands the session on Default rather than inheriting anything.

    :param value: The candidate value, e.g. ``"on"``, or ``None`` when
        the caller did not set / wants to clear the override.
    :returns: The value unchanged when valid, or ``None``.
    :raises OmnigentError: 400 (``invalid_input``) when *value* is
        anything other than ``"on"``, ``"off"``, or ``None``.
    """
    if value is None or value in SUBAGENT_ROUTING_OVERRIDE_VALUES:
        return value
    raise OmnigentError(
        f"invalid subagent_routing_override: {value!r} (expected 'on', 'off', or null to clear)",
        code=ErrorCode.INVALID_INPUT,
    )


def _parse_session_create_metadata(metadata: str) -> SessionCreateMetadata:
    """
    Parse the JSON metadata part from bundled session creation.

    :param metadata: Raw JSON string from the multipart form,
        e.g. ``{"title": "debug auth flow"}``.
    :returns: Validated :class:`SessionCreateMetadata`.
    :raises OmnigentError: If the JSON fails the request schema.
    """
    try:
        parsed = SessionCreateMetadata.model_validate_json(metadata)
        model_override, reasoning_effort = validate_session_model_metadata(
            model_override=parsed.model_override,
            reasoning_effort=parsed.reasoning_effort,
        )
        # Bounds-check the native-terminal args; raises ValueError
        # (wrapped below) on a malformed or oversized list.
        _validate_terminal_launch_args(parsed.terminal_launch_args)
        return parsed.model_copy(
            update={"reasoning_effort": reasoning_effort, "model_override": model_override}
        )
    except (ValidationError, ValueError) as exc:
        raise OmnigentError(
            f"invalid session metadata: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _multipart_missing_detail(field: str) -> dict[str, Any]:
    """
    Build a FastAPI-style missing multipart field error.

    :param field: Missing form field name, e.g. ``"bundle"``.
    :returns: A validation-detail dict for HTTP 422 responses.
    """
    return {
        "type": "missing",
        "loc": ["body", field],
        "msg": "Field required",
        "input": None,
    }


def _require_host_conn_for_worktree(host_id: str | None, request: Request) -> HostConnection:
    """
    Resolve the live host connection for a worktree operation.

    :param host_id: Target host id from the session request, e.g.
        ``"host_a1b2c3d4..."``. ``None`` is rejected — git worktree
        creation requires a host (the server has no filesystem).
    :param request: FastAPI request carrying ``app.state.host_registry``.
    :returns: The live :class:`HostConnection` for ``host_id``.
    :raises OmnigentError: ``invalid_input`` when ``host_id`` is
        ``None``; ``internal_error`` when no host registry is
        configured; ``conflict`` when the host is offline.
    """
    if host_id is None:
        raise OmnigentError(
            "git worktree creation requires host_id",
            code=ErrorCode.INVALID_INPUT,
        )
    host_registry = cast(HostRegistry | None, getattr(request.app.state, "host_registry", None))
    if host_registry is None:
        # Server misconfiguration, not bad client input — mirror
        # _validate_session_workspace, which also returns internal_error.
        raise OmnigentError(
            "host registry is not configured; cannot create a worktree",
            code=ErrorCode.INTERNAL_ERROR,
        )
    host_conn = host_registry.get(host_id)
    if host_conn is None:
        raise OmnigentError(
            f"host {host_id!r} is offline; reconnect the host and try again",
            code=ErrorCode.CONFLICT,
        )
    return host_conn


async def _create_session_worktree(
    *,
    host_id: str | None,
    source_repo: str | None,
    git: SessionGitOptions,
    request: Request,
) -> CreatedWorktree:
    """
    Create a git worktree on the host for a new session branch.

    Validates the branch name server-side (the host re-validates), then
    proxies ``host.create_worktree``. The returned workspace preserves
    the selected subdirectory in the new worktree. See
    designs/SESSION_GIT_WORKTREE.md.

    :param host_id: Target host id, e.g. ``"host_a1b2c3d4..."``.
        Required (worktree creation needs a host).
    :param source_repo: Canonical path of the picked source repo (the
        boundary-validated workspace), e.g. ``"/Users/alice/myrepo"``.
        ``None`` is a programming error and fails loud.
    :param git: Validated git options (``branch_name``, optional
        ``base_branch``).
    :param request: FastAPI request carrying the host registry.
    :returns: The worktree root for rollback, the relocated ``workspace``,
        and ``branch`` (to store as ``git_branch``).
    :raises OmnigentError: ``invalid_input`` for a bad branch name,
        missing source repo, or a host-reported git failure (duplicate
        branch, bad base ref, not a repo); ``conflict`` when the host is
        offline or unresponsive; ``internal_error`` when no host registry
        is configured.
    """
    from omnigent.host.git_worktree import WorktreeError, validate_branch_name
    from omnigent.server.routes._host_worktree import (
        WorktreeHostUnavailableError,
        WorktreeProxyError,
        create_worktree_on_host,
    )

    if source_repo is None:  # pragma: no cover — host_id guarantees a workspace
        raise OmnigentError(
            "git worktree creation requires a source repository workspace",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        validate_branch_name(git.branch_name)
    except WorktreeError as exc:
        raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc

    host_conn = _require_host_conn_for_worktree(host_id, request)
    host_registry = request.app.state.host_registry
    try:
        return await create_worktree_on_host(
            host_registry=host_registry,
            host_conn=host_conn,
            repo_path=source_repo,
            branch_name=git.branch_name,
            base_branch=git.base_branch,
            existing_branch=git.existing_branch,
        )
    except WorktreeHostUnavailableError as exc:
        # Host offline / unresponsive — infra, not user input.
        raise OmnigentError(exc.message, code=ErrorCode.CONFLICT) from exc
    except WorktreeProxyError as exc:
        # Host-reported git failure (dup branch, bad base, not a repo) —
        # user-correctable input.
        raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc


# Opt-in ``?delete_branch=true`` cannot reach git when the host tunnel
# is down (users typically see this as ``runner_online: false``). Refuse
# the delete instead of 404'ing or silently skipping cleanup.
_DELETE_WORKTREE_OFFLINE_MESSAGE = (
    "Cannot delete worktree — runner offline. "
    "Delete session only (delete_branch=false) or wait for the runner to reconnect."
)


async def _remove_session_worktree_best_effort(
    *,
    host_id: str,
    worktree_path: str,
    branch: str,
    delete_branch: bool,
    host_registry: Any,
    reason: str,
    conversation_store: ConversationStore | None = None,
    host_store: HostStore | None = None,
    exclude_conversation_id: str | None = None,
    fail_if_unavailable: bool = False,
    expected_root_fingerprint: str | None = None,
) -> None:
    """
    Best-effort removal of a session's git worktree.

    Used for create-rollback (orphan cleanup) and opt-in session-delete
    and session-archive cleanup. Host-reported git failures are logged so the caller's
    primary operation still completes. When ``fail_if_unavailable`` is
    set, an unreachable host raises ``CONFLICT`` instead of skipping —
    the session is left in place so the caller can retry without
    worktree cleanup.

    :param host_id: Host that owns the worktree, e.g.
        ``"host_a1b2c3d4..."``.
    :param worktree_path: Absolute worktree directory to remove on the
        host, e.g. ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: Branch checked out in the worktree, e.g.
        ``"feature/login"``.
    :param delete_branch: When ``True``, also run ``git branch -D``
        after removing the worktree directory.
    :param host_registry: The ``HostRegistry`` tracking live host
        tunnels, or ``None`` when host support is not wired.
    :param reason: Short label for log lines, e.g.
        ``"create-rollback"``, ``"session-delete"`` or ``"session-archive"``.
    :param conversation_store: Store used to check whether another live
        session shares this directory. ``None`` skips the check — correct
        for create-rollback, whose worktree was made moments ago in the
        same request and cannot be referenced by anything else.
    :param exclude_conversation_id: The conversation whose delete triggered
        this removal, excluded from that check. Required with
        *conversation_store*.
    :param expected_root_fingerprint: Recorded root identity; absent legacy sessions
        may only remove their exact stored workspace.
    :param fail_if_unavailable: When ``True``, raise ``CONFLICT`` if the
        host cannot be reached to run git. Create-rollback leaves this
        ``False`` so a failed create still surfaces its original error.
    """
    from omnigent.server.routes._host_worktree import (
        WorktreeHostUnavailableError,
        WorktreeProxyError,
        list_worktrees_on_host,
        recorded_worktree_root,
        remove_worktree_on_host,
        worktree_root_fingerprint,
    )
    from omnigent.server.routes._workspace_validation import _is_subpath_of

    if host_store is not None:
        host = await asyncio.to_thread(host_store.get_host, host_id, include_deleted=True)
        if host is not None and host.sandbox_provider is not None:
            # Shared sandbox files live until last-binding teardown, including
            # admissions racing this optional worktree cleanup.
            return

    # A fork reusing the source's directory, or several sessions attached to
    # one existing worktree, all run in the same cwd. Removing it under them
    # leaves their runners on a deleted directory, so leave a shared worktree
    # alone and let the last session out clean it up. Checked before host
    # reachability so an offline host does not 409 a delete that would not
    # have touched the directory anyway.
    if conversation_store is not None and exclude_conversation_id is not None:
        cleanup_root = recorded_worktree_root(worktree_path, expected_root_fingerprint)
        if cleanup_root is None:
            _logger.warning(
                "Workspace %s no longer matches its recorded cleanup root", worktree_path
            )
            return
        shared = await asyncio.to_thread(
            conversation_store.has_other_live_session_in_workspace,
            host_id=host_id,
            workspace=cleanup_root,
            exclude_conversation_id=exclude_conversation_id,
            include_subdirectories=True,
            include_archived=True,
        )
        if shared:
            _logger.info(
                "Keeping worktree %s (%s): another session still uses it",
                worktree_path,
                reason,
            )
            return

    if host_registry is None:
        if fail_if_unavailable:
            raise OmnigentError(
                "host registry is not configured; cannot delete a worktree",
                code=ErrorCode.INTERNAL_ERROR,
            )
        return
    host_conn = host_registry.get(host_id)
    if host_conn is None:
        if fail_if_unavailable:
            raise OmnigentError(
                _DELETE_WORKTREE_OFFLINE_MESSAGE,
                code=ErrorCode.CONFLICT,
            )
        _logger.warning(
            "Skipping worktree removal (%s) for %s: host %s offline",
            reason,
            worktree_path,
            host_id,
        )
        return
    try:
        if conversation_store is not None and exclude_conversation_id is not None:
            worktrees = await list_worktrees_on_host(
                host_registry=host_registry,
                host_conn=host_conn,
                repo_path=worktree_path,
                for_cleanup=True,
            )
            # Missing directories can resolve inside an unrelated enclosing repository.
            expected_root = expected_root_fingerprint or worktree_root_fingerprint(worktree_path)
            # Keep worktrees that have been repurposed for another branch or detached HEAD.
            roots = [
                path
                for tree in worktrees
                if isinstance(path := tree.get("path"), str)
                and _is_subpath_of(worktree_path, path)
                and worktree_root_fingerprint(path) == expected_root
                and tree.get("branch") == branch
                and not tree.get("is_main", True)
            ]
            if not roots:
                _logger.warning(
                    "No matching linked worktree for %s; skipping cleanup", worktree_path
                )
                return
            worktree_path = max(roots, key=len)
        await remove_worktree_on_host(
            host_registry=host_registry,
            host_conn=host_conn,
            worktree_path=worktree_path,
            branch=branch,
            delete_branch=delete_branch,
        )
    except WorktreeHostUnavailableError as exc:
        if fail_if_unavailable:
            raise OmnigentError(
                _DELETE_WORKTREE_OFFLINE_MESSAGE,
                code=ErrorCode.CONFLICT,
            ) from exc
        _logger.warning(
            "Best-effort worktree removal (%s) failed for %s: host %s unavailable",
            reason,
            worktree_path,
            host_id,
        )
    except WorktreeProxyError:
        _logger.warning(
            "Best-effort worktree removal (%s) failed for %s",
            reason,
            worktree_path,
            exc_info=True,
        )


def _resolve_subagent_spec(
    *,
    agent: Agent,
    sub_agent_name: str,
    agent_cache: AgentCache | None,
) -> AgentSpec | None:
    """
    Load the parent bundle and resolve a child sub-agent's trusted spec.

    This is the single trusted source for any per-sub-agent launch wiring
    the server derives at create time (terminal-first labels, YOLO
    pass-through args). The spec comes from the server-loaded parent
    bundle — never from caller-supplied request fields — so a caller
    cannot smuggle in launch config a sub-agent's own bundle did not
    declare.

    :param agent: The parent agent row, e.g. the ``polly`` orchestrator,
        whose bundle contains the sub-agent specs.
    :param sub_agent_name: The dispatched sub-agent's name, e.g.
        ``"claude_code"``.
    :param agent_cache: Cache for loading the parsed parent bundle. ``None``
        disables resolution (returns ``None``).
    :returns: The matching child :class:`AgentSpec`, or ``None`` when the
        cache is absent, the bundle fails to load, or no sub-agent matches.
    """
    if agent_cache is None:
        return None
    from omnigent.runtime.workflow import _find_spec_by_name

    try:
        parent_spec = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        ).spec
    except Exception:  # noqa: BLE001
        # A bundle that fails to load here must not break session
        # creation; the session still works, just without the
        # derived labels / launch args.
        _logger.warning(
            "Could not load bundle for agent %s to resolve sub-agent %r spec",
            agent.id,
            sub_agent_name,
            exc_info=True,
        )
        return None
    return _find_spec_by_name(parent_spec, sub_agent_name)


def _require_declared_subagent(
    *,
    agent: Agent,
    sub_agent_name: str,
    agent_cache: AgentCache | None,
) -> None:
    """
    Reject a ``sub_agent_name`` the parent's spec does not declare.

    ``POST /v1/sessions`` persists ``sub_agent_name`` verbatim. The runner
    refuses an unresolvable name with ``sub_agent_unresolved`` on every
    turn, so this gate rejects it up front instead, before any row is
    persisted, mirroring normal dispatch (``tool_dispatch`` rejects an
    undeclared ``agent``) and the ``AGENTSPEC.md`` contract that unlisted
    names are rejected.

    The check runs only when the bundle LOADS and the name is positively
    absent: with no agent cache, or on any load failure, it returns without
    adjudicating and leaves the refusal to the runner.

    :param agent: The parent agent row whose bundle declares the
        sub-agents.
    :param sub_agent_name: The requested sub-agent name to validate.
    :param agent_cache: Cache for loading the parsed parent bundle.
        ``None`` skips the check (cannot resolve the tree).
    :raises OmnigentError: 404 ``NOT_FOUND`` when the bundle loads and
        declares no sub-agent named ``sub_agent_name``.
    """
    if agent_cache is None:
        return
    from omnigent.runtime.workflow import _find_spec_by_name

    try:
        parent_spec = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        ).spec
    except Exception:  # noqa: BLE001
        # Can't load the bundle -> can't prove the name is undeclared. Leave
        # it to the runner, which refuses an undeclared sub-agent on its turns.
        return
    if _find_spec_by_name(parent_spec, sub_agent_name) is None:
        raise OmnigentError(
            f"Sub-agent not declared in parent spec: {sub_agent_name!r}",
            code=ErrorCode.NOT_FOUND,
        )


def _session_model_and_context_window(
    conv: Conversation, spec: AgentSpec | None
) -> tuple[str | None, int | None]:
    from omnigent.llms.context_window import resolve_effective_context_window
    from omnigent.onboarding.provider_config import harness_owns_its_credential

    owns_model = spec is not None and harness_owns_its_credential(
        conv.harness_override or _spec_harness(spec)
    )
    model = spec.executor.model if spec is not None and not owns_model else None
    raw_window = conv.labels.get(_LAST_CONTEXT_WINDOW_LABEL_KEY)
    if isinstance(raw_window, str) and raw_window.isdigit() and (observed := int(raw_window)) > 0:
        return model, observed
    if spec is None:
        return model, None
    try:
        window = resolve_effective_context_window(
            None if owns_model else spec.executor.context_window,
            model,
            model_override=conv.model_override,
        )
    except Exception:  # noqa: BLE001
        _logger.debug("Could not resolve a context window for %s", conv.id, exc_info=True)
        window = None
    return model, window


def _session_live_permission_mode(
    conv: Conversation, *, agent: Agent | None = None
) -> tuple[str, str] | None:
    """
    The harness and permission mode a Claude Code, Codex or Genie session reports.

    Claude Code's reported mode wins over launch flags, while Codex's preset counts
    only when launch settings agree. Genie names its mode in its launch flags.

    :param conv: The session row, e.g. a sub-agent's parent.
    :param agent: The session's already-loaded agent, when available.
    :returns: ``(harness, mode)``, e.g. ``("claude-native", "auto")``, or ``None``
        when the session has no supported, known mode.
    """
    from omnigent.harnesses.claude_native.bridge import claude_launch_permission_mode
    from omnigent.native.permission_modes import genie_permission_mode_from_launch_args
    from omnigent.server.scheduled.harness_settings import codex_confirmed_permission_mode

    claude_mode = conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
    if claude_mode == "unknown":
        claude_mode = "default"
    claude_mode = claude_mode or claude_launch_permission_mode(
        list(conv.terminal_launch_args or [])
    )
    codex_mode = codex_confirmed_permission_mode(conv)
    genie_mode = genie_permission_mode_from_launch_args(conv.terminal_launch_args)
    if not claude_mode and not codex_mode and genie_mode is None:
        return None
    native_agent = _native_coding_agent_for_session(conv, agent=agent)
    if native_agent is None:
        # Genie isn't a native CLI; its flag names the harness, as only Genie reads it.
        return ("genie", genie_mode) if genie_mode is not None else None
    if native_agent.harness == _CODEX_NATIVE_HARNESS and codex_mode:
        return _CODEX_NATIVE_HARNESS, codex_mode
    if native_agent.harness == _CLAUDE_NATIVE_HARNESS and claude_mode:
        return _CLAUDE_NATIVE_HARNESS, claude_mode
    return None


def _inherited_parent_permission_launch_args(
    parent: Conversation | None,
    harness: str | None,
    spec: AgentSpec | None,
    *,
    parent_agent: Agent | None = None,
) -> list[str] | None:
    """
    Launch args that start a sub-agent in the closest match to its parent's mode.

    A child spec that declares its own stance keeps it. A parent mode that skips
    approval isn't inherited, the same as one the creating agent requests.

    :param parent: The child's parent session, or ``None``.
    :param harness: The child's canonical harness, e.g. ``"codex-native"``.
    :param spec: The child's own agent spec, when it loaded.
    :param parent_agent: The parent's already-loaded agent, when available.
    :returns: The CLI args, or ``None`` to keep the harness default.
    """
    if parent is None or harness is None:
        return None
    if spec is not None and _spec_harness(spec) == harness:
        if any(spec.executor.config.get(key) is not None for key in SPEC_PERMISSION_MODE_KEYS):
            return None
    live = _session_live_permission_mode(parent, agent=parent_agent)
    if live is None:
        return None
    mode = inherited_permission_mode(live[0], live[1], harness)
    if mode is None:
        return None
    try:
        return created_session_launch_args(harness, mode)
    except ValueError:
        return None


def _native_subagent_wrapper_labels_from_spec(sub_spec: AgentSpec) -> dict[str, str]:
    """
    Resolve terminal-first wrapper labels from an already-loaded sub-spec.

    :param sub_spec: Trusted child sub-agent spec resolved from the
        parent bundle.
    :returns: ``{wrapper_key: value, ui_key: "terminal"}`` for a native
        sub-agent, or ``{}`` when the sub-agent is not native.
    """
    harness = _spec_harness(sub_spec)
    native_agent = native_coding_agent_for_harness(harness)
    if native_agent is not None:
        return {
            _CLAUDE_NATIVE_WRAPPER_LABEL_KEY: native_agent.wrapper_label,
            _CLAUDE_NATIVE_UI_LABEL_KEY: _CLAUDE_NATIVE_UI_LABEL_VALUE,
        }
    return {}


def _repl_terminal_ui_labels(
    *,
    agent: Agent,
    agent_cache: AgentCache | None,
    harness_override: str | None,
) -> dict[str, str]:
    """
    Resolve the terminal-view label for a session that gets a REPL terminal.

    A non-native session's runner auto-creates the ``omnigent`` REPL
    terminal and stamps ``omnigent.ui: terminal`` only *after* that
    terminal exists. The web UI's "Starting up…" indicator needs the
    label while the terminal is still missing, so that window is empty by
    construction and such sessions fall back to the passive "Connecting…"
    band instead. Stamping the same label at creation closes the gap.

    Mirrors the runner's own auto-create predicate (``hosts_repl_terminal``,
    top-level session — see ``_auto_create_repl_terminal``'s call site in
    ``omnigent/runner/app.py``); the caller adds the host-bound check.

    :param agent: The agent row backing the session.
    :param agent_cache: Cache used to load the parsed bundle. ``None``
        disables resolution (returns an empty dict).
    :param harness_override: The session's stored harness override, if
        any. ``"auto"`` defers the harness to the first-message router,
        so nothing is stamped.
    :returns: ``{ui_key: "terminal"}`` when the runner will host a REPL
        terminal, else ``{}``.
    """
    from omnigent.harness_aliases import hosts_repl_terminal

    if agent_cache is None or harness_override == "auto":
        return {}
    if harness_override:
        harness = harness_override
    else:
        try:
            spec = agent_cache.load(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            ).spec
        except Exception:  # noqa: BLE001
            # Can't resolve the harness -> leave the label to the runner's
            # own later stamp rather than guessing at creation.
            return {}
        harness = _spec_harness(spec)
    if not hosts_repl_terminal(harness):
        return {}
    return {_CLAUDE_NATIVE_UI_LABEL_KEY: _CLAUDE_NATIVE_UI_LABEL_VALUE}


def _reject_reserved_cost_control_label_seed(labels: dict[str, str]) -> None:
    """
    Reject a session-create body that seeds policy-owned labels.

    ``cost_control.*`` is the cost advisor's telemetry namespace and its
    only legitimate writer is the session's bound runner — which cannot
    exist yet at create time, so a seed is always a forgery.

    :param labels: The client-supplied initial labels, e.g.
        ``{"team": "ml"}``.
    :raises OmnigentError: 400 when any ``cost_control.*`` key is
        present.
    """
    reserved = reserved_cost_control_keys(labels)
    if reserved:
        raise OmnigentError(
            f"labels {', '.join(repr(key) for key in reserved)} "
            f"are in the policy-owned {COST_CONTROL_LABEL_NAMESPACE}* "
            "namespace and cannot be set at session creation",
            code=ErrorCode.INVALID_INPUT,
        )


def _scope_muted_label_seed(labels: dict[str, str], user_id: str | None) -> None:
    """
    Store a create request's mute for its caller alone, as a PATCH does.

    The client writes the bare ``omnigent.muted`` key. Left under that key it
    would be an ordinary label that no reader treats as a mute, so the session
    would start unmuted. Call after :func:`_reject_server_reserved_label_seed`,
    which refuses a per-user key sent by the client.

    :param labels: The create request's labels; updated in place.
    :param user_id: The caller, e.g. ``"alice@example.com"``, or ``None`` in
        single-user mode.
    """
    value = labels.pop(MUTED_LABEL_KEY, None)
    # Empty is how a PATCH unmutes; a new session has no mute to clear.
    if value:
        labels[muted_label_key(user_id)] = value


def _reject_server_reserved_label_seed(
    labels: dict[str, str] | None,
    *,
    at_creation: bool = False,
) -> None:
    """
    Reject a client-supplied label map that touches server-internal keys.

    Keys in this set are written exclusively by server internals and must
    not be client-settable — doing so would let callers forge security-
    critical metadata (e.g. the policy-evaluation actor identity).

    :param labels: The client-supplied label mapping, or ``None``.
    :param at_creation: Whether a session is being created, when a continuation
        may carry its predecessor's browser-tool label and copied startup, loop and
        lifecycle attribution labels are discarded.
    :raises OmnigentError: 400 when any reserved key is present.
    """
    if not labels:
        return
    from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
    from omnigent.stores.conversation_store import (
        CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
        STUCK_LABEL_KEY,
        STUCK_NOTIFIED_LABEL_KEY,
    )

    for key in list(labels):
        normalized_key = key.casefold()
        if normalized_key == STARTUP_LABEL or normalized_key.startswith(f"{STARTUP_LABEL}."):
            if not at_creation:
                raise OmnigentError("Startup state is server-owned", code=ErrorCode.INVALID_INPUT)
            # Native /clear copies its predecessor's snapshot labels.
            del labels[key]
        elif normalized_key.startswith(SERVER_OWNED_LABEL_PREFIX):
            # The Chrome browser's labels (binding, provenance marks and stamps) are all
            # server-owned.
            if not at_creation:
                raise OmnigentError(
                    "The Chrome browser's desktop binding is set through its own route"
                    if key == CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY
                    else f"label {key!r} is server-internal and cannot be set by clients",
                    code=ErrorCode.INVALID_INPUT,
                )
            # A /clear copies the source's labels; the server sets these on a new session.
            del labels[key]
    if STUCK_LABEL_KEY in labels or STUCK_NOTIFIED_LABEL_KEY in labels:
        raise OmnigentError(
            "Tool monitoring labels are server-owned", code=ErrorCode.INVALID_INPUT
        )
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL

    if MANAGER_TARGET_LABEL in labels:
        raise OmnigentError(
            "Factory manager labels are server-owned", code=ErrorCode.INVALID_INPUT
        )
    from omnigent.factory.role_launch import ROLE_CONTINUATION_SOURCE_LABEL_KEY
    from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_PREFIX

    if ROLE_CONTINUATION_SOURCE_LABEL_KEY in labels:
        raise OmnigentError(
            "Role continuation requires a validated source", code=ErrorCode.INVALID_INPUT
        )
    if any(key.startswith(PROFILE_LABEL_PREFIX) for key in labels):
        raise OmnigentError(
            "Sandbox profile labels are server-owned", code=ErrorCode.INVALID_INPUT
        )
    from omnigent.session_recovery import reject_recovery_labels

    reject_recovery_labels(labels)
    from omnigent.mcp_selection import MCP_SELECTION_PREFIX

    if any(key.startswith(MCP_SELECTION_PREFIX) for key in labels):
        raise OmnigentError(
            "MCP selection must be changed through the session MCP endpoint",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        FAMILY_PIN_LABEL_PREFIX,
        LOOP_TIMER_LABEL_PREFIX,
        SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_LAUNCH_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
        SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
        SCHEDULED_TASK_POLICIES_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
        SCHEDULED_TASK_SOURCE_LABEL_KEY,
        SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
        SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY,
    )

    if any(key.startswith(FAMILY_PIN_LABEL_PREFIX) for key in labels):
        raise OmnigentError("Family pins are server-owned", code=ErrorCode.INVALID_INPUT)
    from omnigent.stores.conversation_store import (
        AUTO_COMPACT_WINDOW_LABEL_KEY,
        FACTORY_STARTED_BY_LABEL_KEY,
        FACTORY_STOPPED_BY_LABEL_KEY,
        PROJECT_IDENTITY_LABEL_KEYS,
    )

    for key in (FACTORY_STARTED_BY_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY):
        if key in labels:
            if not at_creation:
                raise OmnigentError(
                    "Factory lifecycle attribution is server-owned",
                    code=ErrorCode.INVALID_INPUT,
                )
            del labels[key]
    if any(key.casefold() in PROJECT_IDENTITY_LABEL_KEYS for key in labels):
        raise OmnigentError(
            "The project identity label is server-owned", code=ErrorCode.INVALID_INPUT
        )
    if AUTO_COMPACT_WINDOW_LABEL_KEY in labels:
        if not at_creation:
            raise OmnigentError(
                "The auto-compaction window is server-owned", code=ErrorCode.INVALID_INPUT
            )
        # Clients copy a snapshot's labels on /clear; the server sets the window itself.
        del labels[AUTO_COMPACT_WINDOW_LABEL_KEY]
    for key in list(labels):
        if key.startswith(LOOP_TIMER_LABEL_PREFIX):
            if not at_creation:
                raise OmnigentError(
                    "Loop labels are server-internal", code=ErrorCode.INVALID_INPUT
                )
            # Native /clear may copy loop labels exposed by an older server.
            del labels[key]
    if any(key.startswith(SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX) for key in labels):
        raise OmnigentError(
            "Scheduled run labels are server-internal", code=ErrorCode.INVALID_INPUT
        )
    for key in (
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
        SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        # Deleting a session also deletes the automation this label names.
        SCHEDULED_TASK_SOURCE_LABEL_KEY,
        SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
        # Launches from a session carrying it are shared with that automation's grantees.
        SCHEDULED_TASK_LAUNCH_LABEL_KEY,
        # Clearing it would stop runs from removing policies the automation dropped.
        SCHEDULED_TASK_POLICIES_LABEL_KEY,
        CREATED_BY_SESSION_LABEL_KEY,
    ):
        if key in labels:
            raise OmnigentError(
                f"label {key!r} is server-internal and cannot be set by clients",
                code=ErrorCode.INVALID_INPUT,
            )

    if SIDE_CHAT_SOURCE_LABEL_KEY in labels:
        raise OmnigentError(
            f"label {SIDE_CHAT_SOURCE_LABEL_KEY!r} is server-internal"
            " and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )

    if SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY in labels:
        raise OmnigentError(
            f"label {SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY!r} is server-internal"
            " and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )

    if WORKTREE_ROOT_LABEL_KEY in labels:
        raise OmnigentError(
            f"label {WORKTREE_ROOT_LABEL_KEY!r} is server-internal and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.session_level_cap import reject_level_cap_labels

    if _TURN_ACTOR_LABEL in labels:
        raise OmnigentError(
            f"label {_TURN_ACTOR_LABEL!r} is server-internal and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
    # Permission state is server-owned: a copied value on create grants nothing,
    # and a client may not set it on an existing session.
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
    )

    server_permission_keys = (
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_REVISION_LABEL_KEY,
    )
    if at_creation:
        for key in server_permission_keys:
            labels.pop(key, None)
    elif _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in labels or any(
        key in labels for key in server_permission_keys
    ):
        raise OmnigentError(
            "permission-mode labels are server-internal", code=ErrorCode.INVALID_INPUT
        )
    reject_level_cap_labels(labels)
    # The browser-tool mode is fixed at creation: from the app's header, or the
    # label a continuation copies from its source.
    from omnigent.tools.browser_agent_tools import BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS

    if not at_creation and (
        reserved := sorted(BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS & labels.keys())
    ):
        raise OmnigentError(
            f"label {reserved[0]!r} is set only when a session is created"
            " and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
    # The archive timestamp is stamped by the server on the archive transition
    # only; a client write would forge the retention clock, including on shared
    # sessions the caller does not own.
    if ARCHIVED_AT_LABEL_KEY in labels:
        raise OmnigentError(
            f"label {ARCHIVED_AT_LABEL_KEY!r} is server-internal and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
    # Pins are per-user: the client may only write the bare canonical
    # ``omnigent.pinned`` key (which the route rewrites to the CALLER's per-user
    # key). A suffixed ``omnigent.pinned.<user>`` is server-derived — accepting
    # one from a client would let a caller pin/unpin a shared session for
    # another user, or forge arbitrary per-user pin rows, defeating the per-user
    # isolation. Reject any suffixed form; only the bare key is client-writable.
    suffixed_pin = next(
        (k for k in labels if k.startswith(f"{PINNED_LABEL_KEY}.")),
        None,
    )
    if suffixed_pin is not None:
        raise OmnigentError(
            f"label {suffixed_pin!r} is server-derived; set the bare "
            f"{PINNED_LABEL_KEY!r} key to pin for yourself",
            code=ErrorCode.INVALID_INPUT,
        )
    # Mutes are per-user the same way.
    suffixed_mute = next((k for k in labels if k.startswith(f"{MUTED_LABEL_KEY}.")), None)
    if suffixed_mute is not None:
        raise OmnigentError(
            f"label {suffixed_mute!r} is server-derived; set the bare "
            f"{MUTED_LABEL_KEY!r} key to mute for yourself",
            code=ErrorCode.INVALID_INPUT,
        )
    # Sandbox lifecycle labels are written only by server internals and re-read
    # across a relaunch to rebuild the runner Pod (e.g. the repository it
    # re-clones). A client seed here would forge that reconstruction state, so
    # reserve the whole namespace — every current and future key under it —
    # rather than enumerating one key at a time.
    sandbox_key = next(
        (k for k in labels if k.startswith(MANAGED_SANDBOX_LABEL_NAMESPACE)),
        None,
    )
    if sandbox_key is not None:
        raise OmnigentError(
            f"label {sandbox_key!r} is in the server-internal "
            f"{MANAGED_SANDBOX_LABEL_NAMESPACE}* namespace and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )
    # The codex side-chat child's thread id is what the follow-up path drives
    # ``turn/start`` on (via the parent's bridge). It is written by the server at
    # sub-agent registration; a client seed would let a caller repoint a child at
    # an arbitrary Codex thread on the parent's app-server (the parent's own main
    # thread, a sibling fork) and inject a turn into it — a turn-injection escape
    # of the per-conversation boundary. Reserve it so only server internals set it.
    if _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY in labels:
        raise OmnigentError(
            f"label {_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY!r} is server-internal "
            f"and cannot be set by clients",
            code=ErrorCode.INVALID_INPUT,
        )


def _require_cost_control_label_authority(
    *,
    reserved_keys: Sequence[str],
    tunnel_token: str | None,
    bound_runner_id: str | None,
    allowed_tunnel_tokens: frozenset[str] | None,
    multi_user: bool,
) -> None:
    """
    Authorize a label write touching the policy-owned ``cost_control.*`` keys.

    These are the cost advisor's telemetry labels, so ordinary session
    editors must not set them via PATCH; the advisor's persist proves
    itself with the runner tunnel binding token (allow-listed, or bound
    to this session's runner id — the tunnel route's trust model).
    Single-user servers skip the check: loopback runners may register
    under stable ids unrelated to any token, and there is no second
    identity to forge against.

    :param reserved_keys: The ``cost_control.*`` keys the request tries
        to write, e.g. ``("cost_control.plan",)``. Quoted in the error.
    :param tunnel_token: Value of the ``X-Omnigent-Runner-Tunnel-Token``
        request header, or ``None`` when absent.
    :param bound_runner_id: The session's current ``runner_id``, or
        ``None`` when no runner is bound.
    :param allowed_tunnel_tokens: The server's tunnel-token allow-list,
        or ``None`` when not configured.
    :param multi_user: ``True`` when the server enforces per-user
        permissions (a permission store is configured).
    :raises OmnigentError: 403 when the caller presents no acceptable
        runner proof on a multi-user server.
    """
    if not multi_user:
        return
    keys = ", ".join(repr(key) for key in reserved_keys)
    token = (tunnel_token or "").strip()
    if token:
        if allowed_tunnel_tokens is not None and token in allowed_tunnel_tokens:
            return
        if bound_runner_id is not None and token_bound_runner_id(token) == bound_runner_id:
            return
    raise OmnigentError(
        f"labels {keys} are in the policy-owned "
        f"{COST_CONTROL_LABEL_NAMESPACE}* namespace; only the session's "
        "bound runner may write them",
        code=ErrorCode.FORBIDDEN,
    )


def _persist_stored_session_bundle(
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore,
    metadata: SessionCreateMetadata,
    *,
    agent_id: str,
    agent_name: str,
    agent_bundle_location: str,
    agent_description: str | None,
    runner_id: str | None = None,
    inference_snapshot: dict[str, Any] | None = None,
    inference_model: str | None = None,
    git_branch: str | None = None,
    created_by: str | None = None,
) -> CreatedSessionResponse:
    """
    Persist database rows for a bundle already written to artifacts.

    :param conversation_store: Store that owns the atomic
        conversation-plus-agent transaction.
    :param artifact_store: Store for deleting the bundle on failure.
    :param metadata: Validated session metadata. A set
        ``parent_session_id`` creates the conversation as a
        sub-agent child of that session.
    :param agent_id: New agent id, e.g. ``"ag_abc123"``.
    :param agent_name: Agent name loaded from the uploaded spec.
    :param agent_bundle_location: Artifact key for the stored bundle.
    :param agent_description: Optional description from the spec.
    :param runner_id: Optional runner binding inherited from the
        parent session, e.g. ``"runner_abc123"``.
    :param created_by: Identity of the creating user, recorded on the
        session-scoped agent so its code can only be mutated by the owner.
        ``None`` in single-user mode.
    :returns: Response with the new session id.
    :raises OmnigentError: If the agent insert violates integrity
        checks or the parent session no longer exists.
    :raises SQLAlchemyError: If the database transaction fails for
        any non-integrity reason.
    """
    inference_kwargs: dict[str, Any] = {}
    if inference_snapshot is not None:
        inference_kwargs["inference_snapshot"] = inference_snapshot
    if inference_model is not None:
        inference_kwargs["model_override"] = inference_model
    try:
        created = conversation_store.create_session_with_agent(
            agent_id=agent_id,
            agent_name=agent_name,
            agent_bundle_location=agent_bundle_location,
            agent_description=agent_description,
            title=metadata.title,
            labels=metadata.labels,
            reasoning_effort=metadata.reasoning_effort,
            workspace=metadata.workspace,
            git_branch=git_branch,
            terminal_launch_args=metadata.terminal_launch_args,
            parent_conversation_id=metadata.parent_session_id,
            runner_id=runner_id,
            project_id=metadata.project_id,
            host_id=metadata.host_id,
            created_by=created_by,
            **inference_kwargs,
        )
    except ConversationNotFoundError as exc:
        # Parent was authorized by the caller but vanished (deleted)
        # before the insert transaction ran.
        _delete_stored_session_bundle_after_failure(
            artifact_store,
            agent_bundle_location,
        )
        raise OmnigentError(
            str(exc),
            code=ErrorCode.NOT_FOUND,
        ) from exc
    except IntegrityError as exc:
        _delete_stored_session_bundle_after_failure(
            artifact_store,
            agent_bundle_location,
        )
        # Expected integrity failures here are uniqueness collisions:
        # generated agent id, generated conversation id, or
        # agents.session_id. The route maps those to 409.
        raise OmnigentError(
            f"session agent write failed integrity checks: {exc.orig}",
            code=ErrorCode.ALREADY_EXISTS,
        ) from exc
    except SQLAlchemyError:
        _delete_stored_session_bundle_after_failure(
            artifact_store,
            agent_bundle_location,
        )
        raise

    # The create request has no conv id in its URL; stamp the minted id so
    # the create span joins the session's session.id group.
    from omnigent.runtime import telemetry

    telemetry.set_session_id(created.conversation.id)
    return CreatedSessionResponse(
        session_id=created.conversation.id,
        agent_id=agent_id,
        agent_name=agent_name,
    )


def _persist_session_for_uploaded_agent(
    conversation_store: ConversationStore,
    metadata: SessionCreateMetadata,
    agent: Agent,
    *,
    runner_id: str | None = None,
    inference_snapshot: dict[str, Any] | None = None,
    inference_model: str | None = None,
    git_branch: str | None = None,
) -> CreatedSessionResponse:
    """
    Persist a top-level session bound to the agent row of an earlier, identical upload.

    Other sessions may use the row and its bundle, so a failure here leaves both.

    :param conversation_store: Store for the new conversation.
    :param metadata: Validated top-level session metadata.
    :param agent: The upload's agent (:func:`omnigent.server.bundles.uploaded_agent_for`).
    :param runner_id: Optional runner binding, e.g. ``"runner_abc123"``.
    :returns: Response with the new session id.
    :raises OmnigentError: If the conversation insert violates integrity checks.
    :raises SQLAlchemyError: If the database transaction fails for
        any non-integrity reason.
    """
    try:
        conversation = conversation_store.create_conversation(
            agent_id=agent.id,
            title=metadata.title,
            runner_id=runner_id,
            host_id=metadata.host_id,
            workspace=metadata.workspace,
            git_branch=git_branch,
            terminal_launch_args=metadata.terminal_launch_args,
            project_id=metadata.project_id,
            inference_snapshot=inference_snapshot,
            labels=metadata.labels,
            reasoning_effort=metadata.reasoning_effort,
            model_override=inference_model,
        )
    except IntegrityError as exc:
        raise OmnigentError(
            f"session write failed integrity checks: {exc.orig}",
            code=ErrorCode.ALREADY_EXISTS,
        ) from exc

    from omnigent.runtime import telemetry

    telemetry.set_session_id(conversation.id)
    return CreatedSessionResponse(
        session_id=conversation.id,
        agent_id=agent.id,
        agent_name=agent.name,
    )


def _delete_stored_session_bundle_after_failure(
    artifact_store: ArtifactStore,
    agent_bundle_location: str,
) -> None:
    """
    Delete an uploaded bundle after database creation fails.

    Cleanup failures are logged but suppressed so the original
    exception remains the error seen by callers.

    :param artifact_store: Store that contains the uploaded bundle.
    :param agent_bundle_location: Artifact key to delete, e.g.
        ``"ag_abc123/a1b2c3d4"``.
    :returns: None.
    """
    try:
        artifact_store.delete(agent_bundle_location)
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to delete uploaded session bundle %s after rollback",
            agent_bundle_location,
            exc_info=True,
        )


_MAX_OWNER_LINEAGE_DEPTH = 32


def _lineage_session_owner(
    conversation_store: ConversationStore, conv: Conversation
) -> str | None:
    """Return the nearest owner grant in the session lineage, if known."""
    current = conv
    for _ in range(_MAX_OWNER_LINEAGE_DEPTH):
        owner = conversation_store.get_session_owner(current.id, owner_only=True)
        if owner is not None:
            return owner
        if current.parent_conversation_id is None:
            return None
        parent = conversation_store.get_conversation(current.parent_conversation_id)
        if parent is None:
            return None
        current = parent
    return None


def _runner_launch_owner(
    conversation_store: ConversationStore, conv: Conversation, runner_id: str
) -> str | None:
    """Return the owner of the topmost session bound to the runner."""
    top = conv
    for _ in range(_MAX_OWNER_LINEAGE_DEPTH):
        parent_id = top.parent_conversation_id
        parent = conversation_store.get_conversation(parent_id) if parent_id is not None else None
        if parent is None or parent.runner_id != runner_id:
            return conversation_store.get_session_owner(top.id, owner_only=True)
        top = parent
    return None


async def _inheritable_parent_runner_id(
    parent_conv: Conversation,
    *,
    user_id: str | None,
    runner_router: RunnerRouter | None,
    conversation_store: ConversationStore,
) -> str | None:
    """Return the parent's runner only when its owner permits inheritance."""
    runner_id = parent_conv.runner_id
    if runner_id is None or user_id is None or runner_router is None:
        return runner_id
    runner_owner = runner_router.runner_owner(runner_id)
    if runner_owner is None:
        # Offline runners take their owner from the launch session.
        runner_owner = await asyncio.to_thread(
            _runner_launch_owner, conversation_store, parent_conv, runner_id
        )
    if runner_owner is None or runner_owner != user_id:
        return None
    return runner_id


async def _authorize_bundled_parent_and_inherit_runner(
    parent_session_id: str,
    *,
    user_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    reuse_authorized_parent: bool = False,
) -> tuple[Conversation | None, str | None]:
    """
    Authorize a bundled create's parent link and resolve runner affinity.

    The caller must have READ access to the parent session
    before inheriting anything, mirroring the JSON create path —
    without this, a forged parent link lets the caller inherit runner
    bindings and parent a session they don't control. On success the
    parent's runner binding is inherited (sub-agent co-location),
    subject to a defense-in-depth ownership check: a runner the
    caller doesn't own is not inherited.

    :param parent_session_id: The requested parent session id,
        e.g. ``"conv_abc123"``.
    :param user_id: Authenticated caller, e.g. ``"alice@example.com"``.
    :param permission_store: Permission store for the access
        check; ``None`` in single-user / no-auth mode.
    :param conversation_store: Store for the parent-conversation read.
    :param runner_router: Router for the runner-ownership check;
        ``None`` skips it.
    :param reuse_authorized_parent: Reuse the row read for this access check.
    :returns: The authorized parent and inherited runner id. The runner id
        is ``None`` when absent or ownership disallows inheritance.
    :raises OmnigentError: 403/404 when the caller may not access the
        parent session.
    """
    parent_conv = await _require_access(
        user_id,
        parent_session_id,
        LEVEL_READ,
        permission_store,
        conversation_store,
        read_conversation=reuse_authorized_parent,
    )
    if parent_conv is None:
        parent_conv = await asyncio.to_thread(
            conversation_store.get_conversation, parent_session_id
        )
    if parent_conv is None:
        return None, None
    inherited_runner_id = await _inheritable_parent_runner_id(
        parent_conv,
        user_id=user_id,
        runner_router=runner_router,
        conversation_store=conversation_store,
    )
    return parent_conv, inherited_runner_id


async def _notify_runner_of_bundled_child(
    session_id: str,
    agent_id: str,
    runner_router: RunnerRouter | None,
    conversation: Conversation | None = None,
    *,
    conversation_store: ConversationStore | None = None,
    initializer: RunnerSessionInitializer | None = None,
) -> None:
    """
    Notify the inherited runner that a bundled child session exists.

    Lets the runner initialize per-session state (inbox queue,
    agent-id cache) before the first forwarded event, mirroring the
    JSON create path's post-create notify. Failures are logged and
    swallowed — the notify is additive and must not fail the create.

    :param session_id: The new child session id, e.g. ``"conv_abc123"``.
    :param agent_id: The child's session-scoped agent id,
        e.g. ``"ag_abc123"``.
    :param runner_router: Router used to resolve the bound runner's
        client; ``None`` falls back to the in-process runner.
    :param conversation: The created child row. When given, the runner gets
        the full session-init envelope, so it seeds the requested model and
        effort instead of fetching them back; ``None`` sends the id-only body.
    :param conversation_store: Store to read the child row from when
        *conversation* is not given. The read is best-effort like the envelope
        build: the session is already persisted, so a failed read sends the
        id-only body instead of failing the create.
    :param initializer: The server's session-init coordinator. When given, the
        notify is recorded as the runner tunnel's setup of the child, so a recovery
        of the parent's tree joins it instead of resuming the child's first turn.
    :returns: None.
    """
    runner_client = await _get_runner_client(session_id, runner_router)
    if runner_client is None:
        return
    body: dict[str, Any] = {
        "session_id": session_id,
        "agent_id": agent_id,
        "sub_agent_name": None,
    }
    enveloped = False
    instructions_read = SessionInstructionsRead()
    if conversation is not None or conversation_store is not None:
        try:
            if conversation is None and conversation_store is not None:
                conversation = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
            if conversation is not None:
                # The route forwards any initial input itself right after
                # this notify, so a recovery turn would run it twice.
                body, instructions_read = await read_session_init_payload(
                    build_runner_session_init_payload(
                        conversation,
                        server_version=VERSION,
                        suppress_recovery_turn=True,
                    ),
                    conversation,
                )
                body = await with_execution_source(
                    body, conversation, conversations=conversation_store
                )
                enveloped = True
        except Exception:  # noqa: BLE001 — must not fail the create, as on the JSON path.
            # The runner falls back to fetching the row.
            _logger.warning(
                "session-init envelope build failed for bundled session %s; "
                "sending the id-only body",
                session_id,
                exc_info=True,
            )
    try:
        send = runner_client.post("/v1/sessions", json=body, timeout=10.0)
        # An id-only fallback isn't a full setup, so it isn't recorded.
        if initializer is not None and conversation is not None and enveloped:
            send = initializer.record(conversation, runner_client, send, read=instructions_read)
        else:
            send = complete_session_init(session_id, send, instructions_read, initializer)
        # A tunnel-backed runner client ignores httpx timeouts, so the deadline is
        # enforced here, as on the JSON path. A slow init goes on in the runner.
        await asyncio.wait_for(send, 10.0)
    except Exception:  # noqa: BLE001 — the notify is best effort, as on the JSON path.
        _logger.warning(
            "Failed to notify runner about bundled session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _registered_runner_id(
    runner_router: RunnerRouter | None,
    raw_runner_id: str,
    *,
    user_id: str | None = None,
) -> str:
    """
    Validate a runner id from ``PATCH /v1/sessions/{id}``.

    When ``user_id`` is provided the function also enforces runner
    ownership: only the user who established the tunnel may
    bind sessions to that runner.

    :param runner_router: Router backed by the live tunnel registry.
        ``None`` means this server cannot bind runners.
    :param raw_runner_id: Runner id from the request body, e.g.
        ``"runner_abc123"``.
    :param user_id: Authenticated caller, e.g.
        ``"alice@example.com"``. ``None`` skips the ownership
        check (single-user / no-auth mode).
    :returns: Trimmed registered runner id.
    :raises OmnigentError: If the id is empty, the router is
        unavailable, the runner is not registered, or the caller
        does not own the runner.
    """
    runner_id = raw_runner_id.strip()
    if not runner_id:
        raise OmnigentError(
            "runner_id must not be empty",
            code=ErrorCode.INVALID_INPUT,
        )
    if runner_router is None:
        raise OmnigentError(
            "runner router is not configured",
            code=ErrorCode.INTERNAL_ERROR,
        )
    if not runner_router.runner_is_online(runner_id):
        raise OmnigentError(
            f"runner {runner_id!r} is not registered",
            code=ErrorCode.INVALID_INPUT,
        )
    # Enforce runner ownership. A caller must own the runner
    # they are trying to bind to a session.
    if user_id is not None:
        runner_owner = runner_router.runner_owner(runner_id)
        if runner_owner is not None and runner_owner != user_id:
            raise OmnigentError(
                f"runner {runner_id!r} is not owned by the requesting user",
                code=ErrorCode.FORBIDDEN,
            )
    return runner_id


def _latest_message_preview(
    items: list[ConversationItem],
    limit_chars: int = _CHILD_PREVIEW_LIMIT,
) -> str | None:
    """
    Return a single-line text preview from newest-first message items.

    Powers the sub-agent rail row's status line so the user can see what
    the child is saying without opening it. The caller supplies a
    batched newest-first message list for one child; this function joins
    ``input_text`` / ``output_text`` blocks from the first non-meta
    message with text, collapses whitespace, and truncates to
    ``limit_chars``. Hidden meta messages carry durable runner context
    and must never be shown as user-facing previews.

    :param items: Newest-first message items for one conversation.
    :param limit_chars: Max preview length in characters,
        e.g. ``150``.
    :returns: Truncated single-line preview text, e.g.
        ``"I'll search the codebase for references…"``, or ``None``.
    """
    for item in items:
        if not isinstance(item.data, MessageData) or item.data.is_meta:
            continue
        parts: list[str] = []
        for block in item.data.content:
            block_type = block.get("type")
            text = block.get("text")
            if block_type == "input_text" and isinstance(text, str):
                parts.append(humanize_mention_markers(text))
            elif block_type == "output_text" and isinstance(text, str):
                parts.append(text)
        collapsed = " ".join(" ".join(parts).split())
        if not collapsed:
            continue
        if len(collapsed) <= limit_chars:
            return collapsed
        # Trim to one char less than the limit so the trailing ellipsis
        # keeps the field at ``limit_chars`` total.
        return collapsed[: max(0, limit_chars - 1)].rstrip() + "…"
    return None


def _child_session_current_task_status_from_cached_status(status: object) -> str | None:
    """
    Map cached session lifecycle status onto child-summary task status.

    :param status: Cached ``session.status`` value.
    :returns: Public ``ChildSessionSummary.current_task_status`` value.
    """
    if status in ("running", "waiting"):
        return "in_progress"
    if status == "idle":
        return "completed"
    if status == "failed":
        return "failed"
    return None


def _child_session_summary_from_conversation(
    conv: Conversation,
    parent_session_id: str,
    last_message_preview: str | None,
    *,
    cached_status: str | None = None,
) -> ChildSessionSummary:
    """
    Build a :class:`ChildSessionSummary` from a child conversation.

    Parses the canonical sub-agent title format
    ``"{agent_type}:{session_name}"`` written by
    :func:`omnigent.tools.builtins.spawn._spawn_one`, plus the
    3-segment ``"ui:{agent_name}:{user_label}"`` form written by the
    Web UI "Add agent" flow (surfaced as ``tool={agent_name}`` and
    ``session_name={user_label}``). Tolerates malformed/legacy rows:
    if the title is ``None`` or has no colon, ``tool`` falls back to
    the raw title and ``session_name`` is ``None`` — the row is still
    surfaced so debug views can investigate.

    Native-harness children are the exception: their titles are
    uniqueness keys built from opaque runtime ids, so Codex and Claude
    rows take ``tool`` from their labels instead of the title.

    ``busy`` is derived from the relay-fed ``_session_status_cache``
    (the tasks table has been removed). ``agent_id`` and ``agent_name``
    are read from the conversation row directly.

    :param conv: A child :class:`Conversation` row
        (``kind="sub_agent"``) from
        :meth:`ConversationStore.list_conversations`.
    :param parent_session_id: The parent session id from the
        route, e.g. ``"conv_parent987"``. Passed in rather than
        re-reading from ``conv.parent_conversation_id`` to keep
        the helper indifferent to legacy rows where the FK might
        be missing.
    :param last_message_preview: Preview text derived from a batched
        child-message lookup, or ``None`` when no visible message exists.
    :param cached_status: Session status to derive ``busy`` /
        ``current_task_status`` from, e.g. ``"running"``. ``None`` reads the
        live ``_session_status_cache``, then the row's ``live_status``; a
        status-edge publisher passes the edge's own value so a burst of
        transitions fans out one summary per edge instead of the latest status
        repeated.
    :returns: A populated :class:`ChildSessionSummary`.
    """
    display_title = title_without_closed_marker(conv.title, conversation_id=conv.id)
    # Child sessions aren't pinnable (the pin affordance lives on top-level
    # sidebar rows only), but strip any per-user ``omnigent.pinned.<user>`` keys
    # defensively so a shared child's summary can never expose another viewer's
    # pin key. No collapse-to-canonical here: there's no pin to surface.
    raw_labels = {
        k: v
        for k, v in conv.labels.items()
        # Nor the Chrome browser's server-owned labels, the owner's desktop among them.
        if not k.startswith(
            (f"{PINNED_LABEL_KEY}.", f"{MUTED_LABEL_KEY}.", SERVER_OWNED_LABEL_PREFIX)
        )
    }
    labels = labels_with_closed_status(raw_labels, conv.title, conversation_id=conv.id)
    tool: str | None
    session_name: str | None
    if _is_codex_native_subagent(conv):
        # Codex-native child: surface the Codex-assigned nickname/role as
        # ``tool`` and the raw thread id as ``session_name`` for correlation.
        tool = _codex_subagent_display_tool(labels)
        session_name = labels.get(_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY)
    elif _is_claude_native_subagent(conv):
        # Claude-native child: the title is "{agentType}:{subagent_id}" — an
        # opaque uniqueness key whose halves are both unreadable once the
        # agent type is plugin-namespaced. Surface the Task description (or
        # the bare agent name) as ``tool`` and keep the raw Claude id as
        # ``session_name`` for correlation.
        tool = _claude_subagent_display_tool(conv, labels)
        session_name = labels.get(_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY)
    elif _is_devin_native_subagent(conv):
        # Devin-native child: the title is "devin-native-ui-subagent:{agent_id}",
        # an opaque uniqueness key. Surface the run_subagent title as ``tool`` and
        # the raw Devin agent_id as ``session_name`` for correlation.
        tool = _devin_subagent_display_tool(labels)
        session_name = labels.get(_DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY)
    elif display_title and ":" in display_title:
        head, _, tail = display_title.partition(":")
        if head == _UI_ADDED_AGENT_TITLE_PREFIX and ":" in tail:
            # User-added agent: "ui:<agent_name>:<user_label>". Surface the
            # bound agent as ``tool`` and the user's label as ``session_name``
            # so the Agents rail renders it like any other child row.
            agent_name, _, user_label = tail.partition(":")
            tool = agent_name
            session_name = user_label
        else:
            tool = head
            session_name = tail
    else:
        tool = display_title or None
        session_name = None

    # Derive busy from the relay-fed cache, falling back to the persisted row
    # status on a replica without the runner's tunnel.
    if cached_status is None:
        cached_status = _session_status_cache.get(conv.id)
    if cached_status is None:
        cached_status = conv.live_status
    if cached_status in ("running", "waiting"):
        busy = True
    else:
        busy = False
    last_task_error = _last_task_error_from_labels(labels)
    current_task_status = _child_session_current_task_status_from_cached_status(cached_status)
    if last_task_error is not None:
        current_task_status = "failed"

    # For Codex children, fall back to the prompt label as preview when the
    # real transcript has not arrived yet — avoids synthesizing a user message
    # just so the rail has something to show.
    if last_message_preview is None and _is_codex_native_subagent(conv):
        raw_prompt = labels.get(_CODEX_NATIVE_SUBAGENT_PROMPT_LABEL_KEY)
        if raw_prompt:
            collapsed = " ".join(raw_prompt.split())
            last_message_preview = collapsed[:_CHILD_PREVIEW_LIMIT] or None

    routing_decision_id = conv.labels.get(ROUTING_DECISION_LABEL_KEY)
    return ChildSessionSummary(
        id=conv.id,
        parent_session_id=parent_session_id,
        title=display_title,
        task_summary=conv.task_summary,
        tool=tool,
        session_name=session_name,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        # agent_id comes from the conversation row; agent_name and task_id
        # are no longer available from the (removed) tasks table.
        agent_id=conv.agent_id,
        agent_name=None,
        current_task_id=None,
        current_task_status=current_task_status,
        busy=busy,
        labels=labels,
        last_task_error=last_task_error,
        last_message_preview=last_message_preview,
        # Surface the sub-agent's parked-elicitation count from the same
        # in-memory index that feeds the sidebar badge, so the Agents
        # rail can flag a child that's awaiting user input.
        pending_elicitations_count=pending_elicitations.count_for(conv.id),
        # The model routing picked for this child, reported only when a
        # decision actually produced it: a user-pinned model_override is not a
        # routed model, and reporting one with a null decision id makes the
        # two fields contradict each other. The decision is joined through a
        # conversation label rather than a new column.
        routed_model=conv.model_override if routing_decision_id is not None else None,
        routing_decision_id=routing_decision_id,
    )


def _mcp_tool_result(rpc_id: int | str | None, text: str) -> Response:
    """
    Wrap a plain-text tool result in a JSON-RPC 2.0 MCP ``tools/call`` response.

    :param rpc_id: The JSON-RPC request id (may be int, str, or ``None``
        for notifications), e.g. ``1``.
    :param text: The tool output text to embed in the ``content`` block.
    :returns: A :class:`Response` with ``Content-Type: application/json``
        carrying the JSON-RPC 2.0 envelope with a single ``text`` content block.
    """
    body = json.dumps(
        {"jsonrpc": "2.0", "id": rpc_id, "result": {"content": [{"type": "text", "text": text}]}}
    )
    return Response(content=body, media_type="application/json")


async def _handle_advise_models_mcp(
    rpc_id: int | str | None,
    conv: Any,
    arguments: dict[str, Any],
    agent_store: Any,
    *,
    session_id: str | None = None,
    runner_router: Any = None,
) -> Response:
    """
    Server-side handler for ``sys_advise_models`` MCP tool calls.

    Intercepts the call before the runner forward because the deployment's
    routing backends live in the server process.

    :param rpc_id: The JSON-RPC request id.
    :param conv: The :class:`Conversation` for this session.
    :param arguments: Parsed tool arguments from the LLM.
    :param agent_store: Store for agent lookup (used to resolve sub-agent harnesses).
    :returns: A JSON-RPC 2.0 ``tools/call`` result response.
    """
    tasks = arguments.get("tasks")
    if not isinstance(tasks, list):
        return _mcp_tool_result(
            rpc_id, json.dumps({"error": "tasks must be a list", "router_on": False})
        )

    from omnigent.server.routing_backend import backends_from_caps

    caps = get_caps()
    routing_client = backends_from_caps(caps).any()
    if routing_client is None:
        return _mcp_tool_result(rpc_id, json.dumps({"router_on": False, "recommendations": []}))

    from omnigent.models.model_catalog import spec_harness
    from omnigent.server.smart_routing import _WORKER_NAME_TO_HARNESS, fetch_runner_models

    # Fetch live model catalog from the runner once; used below to populate
    # per-agent model lists when the caller omits explicit models.
    # Keys are worker names ("self", "claude_code", etc.) as returned by
    # catalog_for_spec. None when runner discovery is unavailable.
    _runner_catalog: dict[str, list[str]] | None = None
    if session_id is not None and runner_router is not None:
        _runner_client = await _get_runner_client(session_id, runner_router)
        if _runner_client is not None:
            _runner_catalog = await fetch_runner_models(session_id, _runner_client)

    # Resolve the parent agent spec to look up sub-agent harnesses.
    spec: Any | None = None
    if conv.agent_id is not None:
        agent_obj = await asyncio.to_thread(agent_store.get, conv.agent_id)
        if agent_obj is not None:
            try:
                spec = (
                    get_agent_cache()
                    .load(
                        agent_obj.id,
                        agent_obj.bundle_location,
                        expand_env=agent_obj.operator_authored,
                    )
                    .spec
                )
            except Exception:  # noqa: BLE001
                _logger.debug(
                    "_handle_advise_models_mcp: failed to load spec for agent=%s", conv.agent_id
                )

    def _resolve_harness_for_worker(agent: str) -> str | None:
        if spec is not None:
            sub_agents = getattr(spec, "sub_agents", None) or []
            for sub in sub_agents:
                if getattr(sub, "name", None) == agent:
                    h = spec_harness(sub)
                    if h:
                        return h
                    break
        return _WORKER_NAME_TO_HARNESS.get(agent)

    recommendations: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        title = task.get("title", "")
        task_text = task.get("task", "")
        agents_spec = task.get("agents")
        if not isinstance(agents_spec, list) or not agents_spec:
            continue

        # Build harness→models map for the routing client, plus two reverse
        # maps for resolving the chosen agent after the verdict:
        # - harness_to_agent: preferred path when the judge picks a harness
        # - model_to_agent: fallback when harness is absent or unrecognised
        # Insertion order is preserved; first-agent-wins dedup applies when
        # the same model appears in multiple harness lists.
        model_to_agent: dict[str, str] = {}
        harness_to_agent: dict[str, str] = {}
        harness_models: dict[str, list[str]] = {}
        for agent_entry in agents_spec:
            if not isinstance(agent_entry, dict):
                continue
            agent = agent_entry.get("agent", "")
            explicit_models: list[str] | None = agent_entry.get("models")
            if explicit_models is not None and not isinstance(explicit_models, list):
                explicit_models = None
            if explicit_models:
                harness_key = agent  # use agent name as key when models are explicit
                candidates = explicit_models
            else:
                harness_key = _resolve_harness_for_worker(agent) or agent
                # Prefer the worker name, then its normalized harness key.
                candidates = (
                    (_runner_catalog or {}).get(agent)
                    or (_runner_catalog or {}).get(harness_key)
                    or []
                )
            if candidates:
                harness_models.setdefault(harness_key, [])
                harness_to_agent.setdefault(harness_key, agent)
                for m in candidates:
                    if m not in model_to_agent:
                        model_to_agent[m] = agent
                        harness_models[harness_key].append(m)

        if not harness_models:
            recommendations.append(
                {"title": title, "agent": None, "model": None, "rationale": "no candidates"}
            )
            continue
        try:
            verdict = await routing_client.route(task_text, harness_models)
        except Exception:  # noqa: BLE001  # routing failures must not crash the advisor
            _logger.exception("_handle_advise_models_mcp: route failed task=%r", title)
            verdict = None
        if verdict is None:
            recommendations.append(
                {
                    "title": title,
                    "agent": None,
                    "model": None,
                    "rationale": "router returned no verdict",
                }
            )
        else:
            # Prefer the judge's harness pick; fall back to model ownership.
            chosen_agent = (
                harness_to_agent.get(verdict.harness) if verdict.harness else None
            ) or model_to_agent.get(verdict.model)
            recommendations.append(
                {
                    "title": title,
                    "agent": chosen_agent,
                    "model": verdict.model,
                    "rationale": verdict.rationale,
                }
            )

    return _mcp_tool_result(
        rpc_id, json.dumps({"router_on": True, "recommendations": recommendations})
    )


def _mcp_ok_response(rpc_id: int | str | None, result: dict[str, Any]) -> Response:
    """
    Wrap *result* in a JSON-RPC 2.0 success response.

    :param rpc_id: The JSON-RPC request id (may be int, str, or ``None``
        for notifications), e.g. ``1``.
    :param result: The JSON-serialisable result payload, e.g.
        ``{"tools": [...]}``.
    :returns: A :class:`Response` with ``Content-Type: application/json``
        carrying the JSON-RPC 2.0 envelope.
    """
    body = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result})
    return Response(content=body, media_type="application/json")


def _mcp_error_response(
    rpc_id: int | str | None,
    code: int,
    message: str,
) -> Response:
    """
    Wrap an error in a JSON-RPC 2.0 error response.

    :param rpc_id: The JSON-RPC request id. Use ``None`` when the id
        could not be parsed, e.g. ``None``.
    :param code: JSON-RPC error code, e.g. ``-32601`` (method not found)
        or ``-32000`` (application error).
    :param message: Human-readable error description,
        e.g. ``"Method not found: 'unsupported/method'"``.
    :returns: A :class:`Response` with ``Content-Type: application/json``
        carrying the JSON-RPC 2.0 error envelope.
    """
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": code, "message": message},
        }
    )
    return Response(content=body, media_type="application/json")


def _mcp_input_required_response(
    rpc_id: int | str | None,
    elicitation_id: str,
    message: str,
    request_state: str,
    session_id: str | None = None,
) -> Response:
    """
    Return an MCP ``InputRequiredResult`` asking the runner to collect
    user approval before retrying the tool call.

    Follows the Multi Round-Trip Requests (MRTR) spec:
    ``https://modelcontextprotocol.io/specification/draft/basic/utilities/mrtr``.
    The ``elicitation_id`` is used as the key in ``inputRequests`` so the
    runner can identify the approval Future without inspecting the opaque
    ``requestState``. When URL-mode is active and ``session_id`` is
    known, adds ``mode``/``url`` to params.

    :param rpc_id: The JSON-RPC request id, e.g. ``1``.
    :param elicitation_id: Server-minted elicitation id used both as the
        ``inputRequests`` key and inside the opaque ``requestState``,
        e.g. ``"elicit_abc123"``.
    :param message: Human-readable prompt shown to the user,
        e.g. ``"Allow tool sys_os_shell?"``.
    :param request_state: Opaque state blob the client echoes on retry.
        Contains the ``elicitation_id`` and ``session_id`` so the server
        can verify authenticity on retry without server-side storage.
    :param session_id: Session/conversation id for constructing the
        approval page URL, e.g. ``"conv_abc123"``. ``None`` omits the
        URL (form mode).
    :returns: A :class:`Response` carrying the JSON-RPC 2.0
        ``InputRequiredResult`` envelope.
    """

    params: dict[str, Any] = {
        "message": message,
        "requestedSchema": {
            "type": "object",
            "properties": {"approved": {"type": "boolean"}},
            "required": ["approved"],
        },
    }
    if session_id is not None and _ELICITATION_MODE == "url":
        params["mode"] = "url"
        params["url"] = f"/approve/{session_id}/{elicitation_id}"
    else:
        params["mode"] = "form"

    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "resultType": "input_required",
                "inputRequests": {
                    elicitation_id: {
                        "method": "elicitation/create",
                        "params": params,
                    }
                },
                "requestState": request_state,
            },
        }
    )
    return Response(content=body, media_type="application/json")


async def _handle_mcp_tools_list(
    rpc_id: int | str | None,
    session_id: str,
    runner_router: RunnerRouter | None,
) -> Response:
    """
    Handle a ``tools/list`` JSON-RPC request for the MCP proxy endpoint.

    Delegates execution to the runner's ``POST
    /v1/sessions/{id}/mcp/execute`` endpoint so that stdio MCP
    subprocesses spawn on the runner's machine (correct ``cwd``,
    env, and tooling). The Omnigent server's role here is routing only —
    policy evaluation happens in ``tools/call``.

    :param rpc_id: The JSON-RPC request id, e.g. ``1``.
    :param session_id: The session id whose agent's tools to list,
        e.g. ``"conv_abc123"``.
    :param runner_router: Router used to get an httpx client pointed
        at the session's runner. ``None`` returns an error.
    :returns: A JSON-RPC 2.0 ``tools/list`` result response, or an
        error response when the runner is unavailable.
    """
    runner_client = await _get_runner_client(session_id, runner_router)
    if runner_client is None:
        # Fall back to the in-process runner client (local single-user mode).
        from omnigent.runtime import get_runner_client

        runner_client = cast("httpx.AsyncClient | None", get_runner_client())
    if runner_client is None:
        return _mcp_error_response(rpc_id, -32000, f"No runner bound for session {session_id!r}")
    _logger.debug(
        "MCP tools/list: delegating to runner execute for session=%r",
        session_id,
        extra={"session_id": session_id},
    )
    try:
        resp = await runner_client.post(
            f"/v1/sessions/{session_id}/mcp/execute",
            json={"method": "tools/list", "params": {}},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Runner MCP execute failed: %s", exc, exc_info=True)
        return _mcp_error_response(rpc_id, -32000, "Runner MCP execute failed.")

    if "error" in data:
        err = data["error"]
        return _mcp_error_response(
            rpc_id, err.get("code", -32000), err.get("message", "unknown error")
        )

    result = data.get("result", {})
    # schemas are already in OpenAI function-tool format from RunnerMcpManager;
    # convert back to MCP inputSchema format for the tools/list response since
    # ProxyMcpManager on the runner expects MCP-shaped tools/list output.
    schemas: list[dict[str, Any]] = result.get("schemas", [])
    tools = []
    for schema in schemas:
        # schema shape: {"type": "function", "name": "srv__tool",
        #                "description": "...", "parameters": {...}}
        tools.append(
            {
                "name": schema.get("name", ""),
                "description": schema.get("description", ""),
                "inputSchema": schema.get("parameters") or {"type": "object", "properties": {}},
            }
        )

    failures: dict[str, str] = result.get("failures", {})
    for srv, msg in failures.items():
        _logger.warning("runner MCP server %r unavailable: %s", srv, msg)

    _logger.debug(
        "MCP tools/list: session=%r returning %d tools, %d failures",
        session_id,
        len(tools),
        len(failures),
        extra={"session_id": session_id},
    )
    return _mcp_ok_response(rpc_id, {"tools": tools})


async def _read_upload_capped(file: UploadFile, limit_bytes: int) -> bytes:
    """
    Read an uploaded file into memory, aborting if it exceeds *limit_bytes*.

    Reads in :data:`_UPLOAD_READ_CHUNK_BYTES` chunks and raises HTTP 413 as
    soon as the cap is crossed, so an oversized upload never buffers more
    than one chunk past the limit.

    :param file: The multipart upload.
    :param limit_bytes: Maximum allowed size in bytes.
    :returns: The full file content.
    :raises HTTPException: 413 when the upload exceeds *limit_bytes*.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit_bytes:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"Attachment exceeds the {limit_bytes // (1024 * 1024)} MB "
                    "limit for this file type."
                ),
            )
        chunks.append(chunk)
    return b"".join(chunks)


# Page size for walking a session's files when totalling its filesystem attachments.
_FILESYSTEM_QUOTA_PAGE_SIZE = 100


def _filesystem_attachment_policy(app_state: Any) -> FilesystemAttachmentPolicy:
    """Return the filesystem attachment policy for the current request.

    ``create_app`` installs a resolver on the app state, which a deployment
    can back with its own per-request setting; an app without one reads the
    server config.

    :param app_state: The FastAPI app's ``state``.
    """
    resolve = getattr(app_state, "filesystem_attachment_policy", None)
    if callable(resolve):
        return cast("FilesystemAttachmentPolicy", resolve())
    from omnigent.server.server_config import filesystem_attachment_policy

    return filesystem_attachment_policy()


async def _require_filesystem_attachment_harness(conv: Conversation, filename: str) -> None:
    """Require a harness supporting local filesystem attachments.

    :param conv: Destination session.
    :param filename: The attached file, named in the error.
    :raises HTTPException: 415 when the session's harness cannot open the file.
    """
    from omnigent.inner.native_attachments import FILESYSTEM_ATTACHMENT_UPLOAD_HARNESSES

    native = await asyncio.to_thread(_native_coding_agent_for_session, conv)
    if native is None or native.harness not in FILESYSTEM_ATTACHMENT_UPLOAD_HARNESSES:
        raise HTTPException(
            status_code=415,
            detail=(
                f"'{filename}' requires a native coding-agent session that supports "
                "local file attachments. This harness cannot open this file type."
            ),
        )


def require_filesystem_attachment_runtime(
    *,
    host_id: str | None,
    runner_id: str | None,
    host_registry: HostRegistry | None,
    tunnel_registry: TunnelRegistry | None,
    runner_router: RunnerRouter | None = None,
    capability: str | None = None,
) -> None:
    """Require a connected build that can deliver and restore native file attachments.

    :param host_id: Session's assigned host, or None before host selection.
    :param runner_id: Session's current runner, when already launched.
    :param host_registry: Live host connections on this server replica.
    :param tunnel_registry: Live runner connections on this server replica.
    :param runner_router: Router used to distinguish a remote host from an offline one.
    :param capability: Capability the files need (see
        :func:`~omnigent.inner.native_attachments.filesystem_attachment_capability`),
        defaulting to the one for the legacy extensions.
    :raises OmnigentError: When the runtime needs an upgrade, connection, or reroute.
    """
    from omnigent.inner.native_attachments import CAP_FILESYSTEM_ATTACHMENTS

    required = capability or CAP_FILESYSTEM_ATTACHMENTS
    host = host_registry.get(host_id) if host_id and host_registry is not None else None
    runner = tunnel_registry.get(runner_id) if runner_id and tunnel_registry is not None else None
    for connection in (host, runner):
        if connection is not None and required not in connection.hello.capabilities:
            if required != CAP_FILESYSTEM_ATTACHMENTS:
                raise OmnigentError(
                    "Update Omnigent on this host and restart it before attaching this "
                    "file type. This host cannot deliver it to the agent as a file.",
                    code=ErrorCode.CONFLICT,
                )
            raise OmnigentError(
                "Update Omnigent on this host and restart it before attaching archives, "
                "Office documents, or databases. This host cannot restore these files "
                "when a session resumes.",
                code=ErrorCode.CONFLICT,
            )
    if host is not None or runner is not None:
        return
    if host_id and runner_router is not None and runner_router.host_is_on_another_replica(host_id):
        raise WrongReplicaError(
            "Attachment support must be checked on the host's server replica",
            host_id=host_id,
        )
    raise OmnigentError(
        "Connect an updated Omnigent host before attaching archives, Office documents, "
        "or databases, then retry.",
        code=ErrorCode.CONFLICT,
    )


def _enforce_filesystem_attachment_policy(
    filenames: Sequence[str],
    *,
    session_id: str | None,
    file_store: FileStore,
    sizes: Sequence[int] | None = None,
) -> int:
    """
    Apply deployment policy to files requiring filesystem tools entering a session.

    Enforces the operator denylist and the per-session file-count and total-byte
    quotas before any bytes are read, so a rejected upload or copy never
    buffers. The server accounts for all stored uploads, including files that
    are not currently present in the runner cache.

    :param filenames: The incoming files' names, e.g. ``["bundle.zip"]``.
    :param session_id: Destination session, whose existing attachments are counted,
        or ``None`` for a new, empty destination.
    :param file_store: Store used to total the session's current usage.
    :param sizes: The incoming files' byte sizes when already known (a copy),
        checked against the per-file and remaining-session limits. ``None``
        for an upload, whose size is enforced by the returned read cap.
    :returns: The byte cap a single upload must stay within.
    :raises HTTPException: 415 when an extension is denied by configuration,
        or 413 when the files would exceed a per-file or per-session quota.
    """
    from omnigent.inner.native_attachments import uses_filesystem_delivery
    from omnigent.server.server_config import (
        filesystem_attachment_denied_extensions,
        filesystem_attachment_file_limit,
        filesystem_attachment_total_bytes_limit,
        filesystem_attachment_upload_limit,
    )

    denied = filesystem_attachment_denied_extensions()
    for filename in filenames:
        suffix = PurePath(filename).suffix.lower()
        if suffix in denied:
            raise HTTPException(
                status_code=415,
                detail=f"Attachments of type '{suffix}' are not accepted by this deployment.",
            )

    max_files = filesystem_attachment_file_limit()
    max_total_bytes = filesystem_attachment_total_bytes_limit()
    per_file = filesystem_attachment_upload_limit()

    used_files = 0
    used_bytes = 0
    after: str | None = None
    # Walk every page: stopping at a fixed page count would let a session hide
    # filesystem attachments behind enough inline ones. The walk ends early once the
    # quota is already exhausted, since the answer can't change after that.
    while (
        session_id is not None
        and used_files + len(filenames) <= max_files
        and used_bytes < max_total_bytes
    ):
        page = file_store.list(
            session_id=session_id,
            limit=_FILESYSTEM_QUOTA_PAGE_SIZE,
            after=after,
            order="asc",
        )
        for stored in page.data:
            # This quota covers the files delivered through filesystem tools.
            if uses_filesystem_delivery(stored.filename, stored.source_metadata):
                used_files += 1
                used_bytes += stored.bytes
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id

    if used_files + len(filenames) > max_files:
        raise HTTPException(
            status_code=413,
            detail=(
                f"This session already holds {used_files} file attachments "
                f"(limit {max_files}). Remove one before attaching another."
            ),
        )
    remaining = max_total_bytes - used_bytes
    if remaining <= 0 or (sizes is not None and sum(sizes) > remaining):
        raise HTTPException(
            status_code=413,
            detail=(
                f"This session's file attachments would exceed the "
                f"{max_total_bytes // (1024 * 1024)} MB limit "
                f"({used_bytes // (1024 * 1024)} MB already used)."
            ),
        )
    if sizes is not None and any(size > per_file for size in sizes):
        raise HTTPException(
            status_code=413,
            detail=(f"File attachments are limited to {per_file // (1024 * 1024)} MB each."),
        )

    # Cap an upload at whichever is smaller: the per-file limit, or the
    # session's remaining budget. Without the second term a single upload could
    # overshoot the session total by nearly a whole file.
    return min(per_file, remaining)


def _model_options_from_wire(raw_models: Any) -> list[dict[str, Any]]:
    """
    Validate runner-returned raw native ``model/list`` data.

    :param raw_models: JSON value from the runner's
        ``{"models": [...]}`` response, e.g. a list of model dicts.
    :returns: Raw model options for the session snapshot; malformed rows
        are skipped so one bad provider row cannot blank the picker.
    :raises ValueError: If the payload is not a list.
    """
    if not isinstance(raw_models, list):
        raise ValueError("Native model options payload must be a list")
    options: list[dict[str, Any]] = []
    for raw_model in raw_models:
        # Skip malformed rows instead of discarding the whole catalog: one
        # provider-supplied oddity must not blank the picker for the session.
        if not isinstance(raw_model, dict):
            continue
        try:
            option = NativeModelOption.model_validate(raw_model)
        except ValidationError:
            _logger.debug("Skipping malformed native model option: %r", raw_model)
            continue
        options.append(option.model_dump(exclude_defaults=True, exclude_none=True))
    return options


# The failure hold's clock; tests replace it to step time.
_model_options_hold_clock = time.monotonic


def _hold_model_options_after_failure(session_id: str) -> None:
    """
    Hold off the snapshot path's next catalog fetch for a session whose fetch failed.

    The hold starts at ``_MODEL_OPTIONS_FAILURE_HOLD_S`` and doubles with each
    consecutive failure, up to ``_MODEL_OPTIONS_FAILURE_HOLD_MAX_S``.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    """
    previous = _model_options_failure_hold.get(session_id)
    hold_s = (
        _MODEL_OPTIONS_FAILURE_HOLD_S
        if previous is None
        else min(previous[0] * 2, _MODEL_OPTIONS_FAILURE_HOLD_MAX_S)
    )
    _model_options_failure_hold[session_id] = (hold_s, _model_options_hold_clock() + hold_s)


def _forget_model_options_fetch(session_id: str, fetch: asyncio.Task[None]) -> None:
    """
    Drop a finished catalog fetch from the in-flight map, unless a newer one replaced it.

    A cancelled fetch finishes a loop turn after its cancel. By then a rebind may
    have started the next fetch under the same session, which must stay tracked.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param fetch: The fetch that finished.
    """
    if _model_options_inflight.get(session_id) is fetch:
        _model_options_inflight.pop(session_id, None)


def _clear_model_options_hold(session_id: str) -> None:
    """
    Let the next snapshot ask for a session's catalog at once: its native pane is up.

    A fetch still in flight was asking the dead backend. It's let go rather than
    cancelled, so a routing wait on it isn't cut short. Its late answer changes
    neither the catalog nor the hold, and the next snapshot can ask the new pane
    at once.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    """
    _model_options_failure_hold.pop(session_id, None)
    _model_options_inflight.pop(session_id, None)


def _model_options_held(session_id: str) -> bool:
    """
    Whether a recent failed catalog fetch still holds off the next one.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :returns: ``True`` while the session's failure hold lasts.
    """
    hold = _model_options_failure_hold.get(session_id)
    return hold is not None and _model_options_hold_clock() < hold[1]


async def _load_model_options(
    runner_client: httpx.AsyncClient,
    session_id: str,
    path: str,
    fallback_path: str | None = None,
) -> None:
    """
    Background single-flight fetch of a session's native model catalog.

    A fetch that ends without a catalog holds off the snapshot path's next one
    (:func:`_hold_model_options_after_failure`); one that succeeds clears the hold.
    A fetch let go before it ends (:func:`_clear_model_options_hold`) changes
    neither the catalog nor the hold.

    :param runner_client: HTTP client pointed at the bound runner.
    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param path: Runner route to query — the unified
        ``"/v1/sessions/conv_abc/model-options"``.
    :param fallback_path: Legacy harness-named route to fall back to when
        *path* 404s (an older runner without the unified route), e.g.
        ``"/v1/sessions/conv_abc/cursor-model-options"``. ``None`` disables
        the fallback.
    """
    # Read the retry schedule off the facade so tests patching
    # ``sessions._MODEL_OPTIONS_RETRY_DELAYS_S`` reach this impl.
    import omnigent.server.routes.sessions as _facade

    delays = _facade._MODEL_OPTIONS_RETRY_DELAYS_S
    for attempt in range(len(delays) + 1):
        try:
            resp = await runner_client.get(path, timeout=5.0)
        except (httpx.HTTPError, ConnectionError):
            _logger.debug(
                "Runner model-options query failed for %s",
                session_id,
                extra={"session_id": session_id},
            )
            break
        if resp.status_code != 200:
            # An older runner has no unified route; drop to the harness-named
            # one without consuming a retry.
            if resp.status_code == 404 and fallback_path and path != fallback_path:
                path = fallback_path
                continue
            # 503 means the native backend (Codex app-server bridge / cursor
            # login) is still booting. Keep the background single-flight alive
            # so the web picker fills without a second manual refresh.
            if resp.status_code == 503 and attempt < len(delays):
                await asyncio.sleep(delays[attempt])
                continue
            break
        try:
            options = _model_options_from_wire(resp.json().get("models", []))
        except (ValueError, KeyError, TypeError, ValidationError):
            _logger.debug(
                "Runner model-options payload malformed for %s",
                session_id,
                extra={"session_id": session_id},
            )
            break
        if not options:
            # Older runners returned 200 + [] for the same not-ready window.
            # Do not cache that empty catalog; retry, then leave the cache
            # cold so a later snapshot can try again.
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
                continue
            break
        if not _is_tracked_model_options_fetch(session_id):
            return
        _model_options_cache[session_id] = options
        _model_options_stale.discard(session_id)
        _model_options_failure_hold.pop(session_id, None)
        _publish_model_options(session_id)
        return
    if _is_tracked_model_options_fetch(session_id):
        _hold_model_options_after_failure(session_id)


def _is_tracked_model_options_fetch(session_id: str) -> bool:
    """
    Whether the running catalog fetch is still the session's tracked one.

    A fetch let go when its pane came back was asking the old backend. The fetch
    that asks the new pane owns the catalog and the hold, so the old one's late
    answer, success or failure, mustn't overwrite either.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :returns: ``True`` when the current task is the session's in-flight fetch.
    """
    return _model_options_inflight.get(session_id) is asyncio.current_task()


#: How many sessions may warm their catalogs at once. A tunnel flap reconnects
#: every session bound to the runner at once, and each warm-up costs a runner
#: round trip plus a provider listing on a worker thread; the cap keeps that
#: burst off the executor the concurrent session re-init needs.
_CATALOG_PREFETCH_CONCURRENCY = 4

#: One semaphore per event loop: the server runs a single loop, but an asyncio
#: primitive cannot be shared across the loops the test suite creates.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by object identity
_catalog_prefetch_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _catalog_prefetch_semaphore() -> asyncio.Semaphore:
    """
    Return this loop's catalog-prefetch concurrency gate.

    :returns: The semaphore bounding concurrent prefetches.
    """
    loop = asyncio.get_running_loop()
    semaphore = _catalog_prefetch_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_CATALOG_PREFETCH_CONCURRENCY)
        _catalog_prefetch_semaphores[loop] = semaphore
    return semaphore


async def _run_catalog_prefetch(
    coro: Coroutine[Any, Any, Any],
    session_id: str,
) -> None:
    """
    Run one best-effort catalog prefetch under the concurrency cap.

    Retrieves its own exception: a prefetch is fire-and-forget, so anything it
    raises (a runner round trip torn down mid-flight, say) would otherwise
    surface as an unretrieved-task warning and drown real errors. A failure
    here just leaves a cold cache, which every reader already handles.

    :param coro: The prefetch coroutine to run.
    :param session_id: Session/conversation identifier, for the log line.
    """
    try:
        async with _catalog_prefetch_semaphore():
            await coro
    except asyncio.CancelledError:
        coro.close()
        raise
    except Exception:  # noqa: BLE001 - best-effort warm-up; a cold cache is fine.
        _logger.debug(
            "Catalog prefetch failed for %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def prefetch_session_routing_catalogs(
    session_id: str,
    conv: Conversation,
    runner_client: httpx.AsyncClient,
) -> None:
    """
    Warm the catalogs routing reads, at session launch instead of at turn time.

    Both are runner-derived, and paying for them while a user's prompt is held
    is what made a first routed message slow: the native picker vocabulary is
    awaited by the turn path when its cached entry is stale, and the runner
    model catalog is a round trip per turn for panes that have no picker
    vocabulary. Started when the runner binds, both land well before the first
    prompt; a turn arriving before they finish still falls back to its own
    inline fetch, so this only ever removes waiting.

    Only routed, live sessions warm anything. Smart Routing is the sole reader
    of these caches, and the caller reconnects *every* session bound to a
    runner — a plain-session host with a flapping tunnel would otherwise spend
    two runner round trips per pane, on nothing, while the session re-init
    running alongside it waits for the same executor. Archived sessions are
    skipped for the same reason: nothing is going to route a turn on them.

    Fire-and-forget: a failed prefetch is a cold cache, which every reader
    already handles.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param conv: Conversation row, read for the routing state and the wrapper
        label.
    :param runner_client: HTTP client pointed at the newly bound runner.
    """
    from omnigent.runner.subagent_routing import routing_class_from_snapshot
    from omnigent.server.smart_routing import prefetch_runner_catalog

    if conv.archived:
        return
    routing_class = routing_class_from_snapshot(
        cost_control_mode=conv.cost_control_mode_override,
        harness_override=conv.harness_override,
        labels=conv.labels,
    )
    if not routing_class.routing_enabled:
        return

    endpoint = _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER.get(
        conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) or ""
    )
    if endpoint is not None and session_id not in _model_options_inflight:
        options_task = asyncio.create_task(
            _run_catalog_prefetch(
                _load_model_options(
                    runner_client,
                    session_id,
                    f"/v1/sessions/{session_id}/model-options",
                    fallback_path=f"/v1/sessions/{session_id}/{endpoint}",
                ),
                session_id,
            )
        )
        _model_options_inflight[session_id] = options_task
        options_task.add_done_callback(
            lambda done, sid=session_id: _forget_model_options_fetch(sid, done)
        )
    _catalog_prefetch_tasks.add(
        task := asyncio.create_task(
            _run_catalog_prefetch(prefetch_runner_catalog(session_id, runner_client), session_id)
        )
    )
    task.add_done_callback(_catalog_prefetch_tasks.discard)


async def _host_model_options_via_registry(
    host_id: str, harness: str = "claude-native"
) -> list[dict[str, Any]] | None:
    """
    Resolve a host's pre-launch catalog for *harness* over its live tunnel.

    Session-side reuse of the new-session picker's source
    (``get_host_model_options`` in ``routes/hosts.py``): the host resolves
    the catalog locally, so no runner is needed.

    :param host_id: Host identifier, e.g. ``"host_a1b2c3"``.
    :param harness: Harness whose catalog to resolve, e.g. ``"pi-native"``.
    :returns: Raw model rows, or ``None`` when the host is not connected,
        rejects the request, or times out.
    """
    registry = get_server_host_registry()
    if registry is None:
        return None
    conn = registry.get(host_id)
    if conn is None:
        return None
    # Local import: keeps routes.hosts out of this module's import graph.
    from omnigent.server.routes.hosts import _proxy_model_options

    try:
        result = await _proxy_model_options(
            host_registry=registry,
            host_conn=conn,
            harness=harness,
        )
    except HTTPException:
        return None
    if result.get("status") != "ok":
        return None
    models = result.get("models")
    return models if isinstance(models, list) else None


async def _load_model_options_from_host(
    session_id: str, host_id: str, harness: str = "claude-native"
) -> None:
    """
    Fill a sleeping native session's cold catalog from its host.

    Reuse the new-session picker's source and notify open clients. Claude's
    preview is stale-marked until the live runner refreshes it; Pi's
    extension replaces its preview when the session resumes.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param host_id: The session's bound host, e.g. ``"host_a1b2c3"``.
    :param harness: Harness whose catalog to resolve. ``"pi-native"`` fills the
        extension-pushed cache (the only store its picker reads) and is never
        stale-marked: the extension's own push replaces it.
    """
    # Read through the facade so tests patching
    # ``sessions._host_model_options_via_registry`` reach this impl.
    import omnigent.server.routes.sessions as _facade

    raw = await _facade._host_model_options_via_registry(host_id, harness)
    if not raw:
        return
    try:
        options = _model_options_from_wire(raw)
    except ValueError:
        return
    if not options:
        return
    if harness == "pi-native":
        # Respect a catalog or explicit clear the extension pushed while we awaited.
        _pushed_model_options_cache.setdefault(session_id, options)
        _publish_model_options(session_id)
        return
    _model_options_cache[session_id] = options
    _model_options_stale.add(session_id)
    _publish_model_options(session_id)


__all__ = [
    "FACTORY_FILE_CONTENT_CACHE_CONTROL",
    "FILE_CONTENT_CACHE_CONTROL",
    "ManagedLaunchWaitTimeoutError",
    "SessionLiveness",
    "_HostLaunchAttempt",
    "_NativeTerminalEnsureOutcome",
    "_RunnerForwardResult",
    "_SessionEventDispatchResult",
    "_activity_http_status",
    "_add_model_usage_delta",
    "_agent_carries_cursor_fork_history",
    "_agent_carries_native_fork_history",
    "_agent_carries_native_fork_history_impl",
    "_agent_forks_opencode_native_session",
    "_agent_is_native",
    "_agent_is_native_impl",
    "_agent_provider_family",
    "_allow_all_edits_eligible",
    "_allow_remember_eligible",
    "_ancestor_session_ids",
    "_announce_session_added",
    "_antigravity_subagent_labels_from_body",
    "_antigravity_subagent_title",
    "_apply_liveness_to_items",
    "_apply_pending_policy_ask_writes",
    "_attachment_disposition",
    "_attention_for_runner",
    "_authorize_bundled_parent_and_inherit_runner",
    "_await_settled_managed_launch",
    "_background_task_delivery_status",
    "_blocked_on_for",
    "_build_actor",
    "_build_evaluation_context",
    "_build_new_item",
    "_build_policy_engine_from_spec",
    "_build_skill_slash_command_policy_body",
    "_canonical_tool_input",
    "_child_session_current_task_status_from_cached_status",
    "_child_session_summary_from_conversation",
    "_claude_launch_memory_labels_for_mode",
    "_claude_native_args_pin_mode",
    "_claude_native_owner_mode_from_args",
    "_claude_native_remember_host",
    "_claude_subagent_display_tool",
    "_clear_model_options_hold",
    "_client_supplied_hook_elicitation_id",
    "_codex_plan_mode_enabled",
    "_codex_subagent_display_tool",
    "_codex_subagent_labels_from_body",
    "_coerce_cumulative_field",
    "_collect_descendant_conversation_ids",
    "_collect_descendant_conversation_ids_paged",
    "_consume_pre_resolved_harness_elicitation",
    "_create_and_publish_antigravity_child",
    "_create_and_publish_codex_child",
    "_create_and_publish_devin_child",
    "_create_session_worktree",
    "_delete_session_tree_files",
    "_delete_stored_session_bundle_after_failure",
    "_derive_terminal_launch_args_from_spec",
    "_devin_subagent_display_tool",
    "_devin_subagent_labels_from_body",
    "_discovery_key",
    "_dispatch_skill_slash_command_to_runner",
    "_drop_claude_launch_args_from_another_host",
    "_emit_continued_session",
    "_emit_create_session",
    "_emit_server_routing_decision",
    "_emit_set_session_model",
    "_emit_turn_completion",
    "_error_item_from_sse",
    "_evaluate_output_policy",
    "_extract_assistant_text_from_event",
    "_extract_claude_native_runner_failure",
    "_extract_persistent_item_from_sse",
    "_extract_user_text_for_routing",
    "_extract_user_text_from_event",
    "_file_content_etag",
    "_find_claude_native_subagent_child",
    "_find_codex_native_subagent_child",
    "_find_devin_native_subagent_child",
    "_find_subagent_child_by_title",
    "_flush_relay_text",
    "_forget_model_options_fetch",
    "_format_sse",
    "_forward_approval_to_runner",
    "_forward_session_change_to_runner",
    "_get_runner_client",
    "_get_runner_client_for_resource_access",
    "_grant_default_public",
    "_handle_advise_models_mcp",
    "_handle_external_session_todos",
    "_handle_mcp_tools_list",
    "_hold_model_options_after_failure",
    "_host_model_options_via_registry",
    "_if_none_match_matches",
    "_inheritable_parent_runner_id",
    "_inherited_parent_permission_launch_args",
    "_invalidate_runner_backed_snapshot_state",
    "_is_acp_executor_harness",
    "_is_claude_native_subagent",
    "_is_codex_native_subagent",
    "_is_devin_native_subagent",
    "_is_kiro_native_session",
    "_labels_with_remembered_launch_mode",
    "_last_task_error_from_labels",
    "_last_task_error_runner_id_from_labels",
    "_latest_assistant_text_from_store",
    "_latest_message_preview",
    "_launch_runner_on_host",
    "_lineage_session_owner",
    "_load_agent_spec_for_session",
    "_load_model_options",
    "_load_model_options_from_host",
    "_managed_launch_failed",
    "_mcp_error_response",
    "_mcp_input_required_response",
    "_mcp_ok_response",
    "_mcp_tool_result",
    "_merge_claude_permission_launch_args",
    "_merge_pending_file_blocks",
    "_message_text",
    "_model_options_from_wire",
    "_model_options_held",
    "_model_usage_bucket",
    "_multipart_missing_detail",
    "_native_ask_gate_lock",
    "_native_coding_agent_for_agent",
    "_native_coding_agent_for_session",
    "_native_subagent_wrapper_labels_from_spec",
    "_native_terminal_ensure_transport_error",
    "_native_terminal_failure_from_runner_response",
    "_native_terminal_name_for_harness",
    "_notify_runner_of_bundled_child",
    "_owner_from_grants",
    "_parse_external_assistant_message",
    "_parse_external_conversation_item",
    "_parse_session_create_metadata",
    "_parse_skill_slash_command",
    "_pending_elicitation_snapshot_for_session",
    "_permission_level_from_grants",
    "_persist_external_assistant_message",
    "_persist_external_codex_approval_mode_change",
    "_persist_external_codex_collaboration_mode_change",
    "_persist_external_model_change",
    "_persist_external_model_options",
    "_persist_external_permission_mode_change",
    "_persist_external_reasoning_effort_change",
    "_persist_external_session_title",
    "_persist_external_subagent_start",
    "_persist_native_policy_notice",
    "_persist_policy_deny_sentinel",
    "_persist_resource_event",
    "_persist_session_status_error_labels",
    "_persist_stored_session_bundle",
    "_pin_claude_permission_launch_args",
    "_policy_notice_from_ensure_response",
    "_poll_request_disconnect",
    "_presentation_labels_for_agent",
    "_presentation_labels_for_agent_impl",
    "_priced_cost_for_display",
    "_provision_managed_sandbox",
    "_proxy_get_session_resources_to_runner",
    "_prune_pre_resolved_harness_elicitations",
    "_prune_session_read_state",
    "_publish_and_persist_resource_event",
    "_publish_and_persist_resource_event_off_loop",
    "_publish_btw_sidechat",
    "_publish_changed_files_invalidated",
    "_publish_codex_approval_mode",
    "_publish_collaboration_mode",
    "_publish_compaction_completed",
    "_publish_compaction_failed",
    "_publish_compaction_in_progress",
    "_publish_elicitation_request_to_ancestors",
    "_publish_elicitation_resolved",
    "_publish_elicitation_resolved_to_ancestors",
    "_publish_error_event",
    "_publish_external_assistant_message",
    "_publish_external_conversation_item",
    "_publish_external_output_reasoning_delta",
    "_publish_external_output_text_delta",
    "_publish_external_tool_output_delta",
    "_publish_input_consumed",
    "_publish_input_deny_terminal",
    "_publish_interrupted",
    "_publish_mcp_startup",
    "_publish_model_options",
    "_publish_permission_mode",
    "_publish_policy_denied",
    "_publish_policy_deny",
    "_publish_resource_event",
    "_publish_sandbox_status",
    "_publish_session_created",
    "_publish_session_superseded",
    "_publish_status",
    "_publish_terminal_pending",
    "_query_host_runner_status",
    "_read_session_for_activity",
    "_read_state_entry",
    "_read_upload_capped",
    "_record_daily_cost",
    "_registered_runner_id",
    "_reject_reserved_cost_control_label_seed",
    "_reject_server_reserved_label_seed",
    "_relay_persist",
    "_relay_persist_error_once",
    "_remembered_claude_continuation_mode",
    "_remove_session_worktree_best_effort",
    "_repl_terminal_ui_labels",
    "_replace_text_in_message_body",
    "_require_codex_approval_mode_forward",
    "_require_collaboration_mode_forward",
    "_require_cost_control_label_authority",
    "_require_declared_subagent",
    "_require_external_status_forward",
    "_require_filesystem_attachment_harness",
    "_require_host_conn_for_worktree",
    "_require_permission_mode_forward",
    "_resolve_harness",
    "_resolve_llm_model",
    "_resolve_skill_meta_text_via_runner",
    "_resolve_subagent_spec",
    "_resource_event_item_from_sse",
    "_routing_decision_item_from_sse",
    "_runner_launch_owner",
    "_same_provider_family",
    "_same_provider_family_impl",
    "_scope_muted_label_seed",
    "_seed_missing_title",
    "_seed_missing_title_from_user_message",
    "_session_change_runner_resolvable",
    "_session_status_from_cache",
    "_session_status_with_child_rollup",
    "_set_background_tasks",
    "_set_background_work_running",
    "_set_blocked_on",
    "_set_read_state",
    "_set_usage_and_record_daily_cost",
    "_signal_harness_elicitation_resolved_by_id",
    "_signal_terminal_resolved_harness_elicitation",
    "_spec_config_flag_explicitly_disabled",
    "_spec_harness",
    "_start_managed_launch_task",
    "_stop_session_host_runner",
    "_stop_session_via_runner",
    "_stop_superseded_loops",
    "_stored_file_to_resource",
    "_stream_live_events",
    "_structured_ask_user_question",
    "_targeted_elicitation_event",
    "_title_content_from_item",
    "_truncate_label",
    "_usage_by_model_for_display",
    "_utc_day",
    "_validate_external_reasoning_effort",
    "_validate_session_workspace",
    "_validate_terminal_launch_args",
    "_validated_cost_control_mode_override",
    "_validated_harness_override",
    "_validated_harness_override_executor_type",
    "_validated_spec_smart_routing_harness",
    "_validated_subagent_routing_override",
    "_wait_for_managed_runner_tunnel",
    "_wait_for_runner_client",
    "announce_hosts_changed",
    "cancel_managed_launch_tasks",
    "cost_display_hidden",
    "prefetch_session_routing_catalogs",
    "runner_tunnel_is_up",
]
