"""Events, stream, and delete session routes."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import itertools
import json
import secrets
import time
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, Never, cast, get_args

import httpx
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from starlette.datastructures import Headers
from starlette.types import Message, Receive, Scope, Send

from omnigent.cli_invocation import cli_invocation
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import (
    add_audit_attrs,
    debug_event,
    debug_sink_enabled,
    mark_request_audit_suppressed,
)
from omnigent.entities import (
    Conversation,
    ErrorData,
    NewConversationItem,
)
from omnigent.entities.conversation import (
    RUNTIME_MESSAGE_ORIGIN,
    parse_item_data,
    without_runtime_origin,
)
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.harness_aliases import is_native_harness
from omnigent.harness_plugins import NativeCodingAgent
from omnigent.harnesses.codex_native.shell_input import shell_command_from_input
from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
from omnigent.host.frames import (
    HARNESS_NOT_CONFIGURED_ERROR_CODE as _HARNESS_NOT_CONFIGURED_ERROR_CODE,
)
from omnigent.host.frames import (
    WORKSPACE_MISSING_ERROR_CODE as _WORKSPACE_MISSING_ERROR_CODE,
)
from omnigent.host.frames import (
    classify_launch_refusal as _classify_launch_refusal,
)
from omnigent.host.frames import (
    workspace_missing_message as _workspace_missing_message,
)
from omnigent.inner.native_attachments import parse_data_uri
from omnigent.mcp_selection import mcp_selection_revision, selected_mcp_spec
from omnigent.native.input_diagnostics import input_attributes
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.launch_failure import (
    CODEX_COMPACTION_MODEL_FAILED,
    CODEX_PROVIDER_AUTH_FAILED,
    classify_native_turn_error,
    diagnose_client_update_required,
    diagnose_codex_compaction_model_failure,
    diagnose_codex_model_rejection,
    diagnose_codex_provider_auth_failure,
    diagnose_content_policy_refusal,
    turn_error_display_message,
)
from omnigent.runner.routing import ROUTING_LABEL_KEYS, RunnerRouter, routing_host_id
from omnigent.runner.transports.ws_tunnel.frames import (
    EventAckFrame,
    EventBatchFrame,
    encode_frame,
)
from omnigent.runtime import (
    inflight_text,
    pending_elicitations,
    pending_inputs,
    session_stream,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.content_resolver import _resolve_message_content
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server import presence
from omnigent.server import session_pull_requests as server_prs
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.activity_logging import ActivityLog, activity_log, log_activity
from omnigent.server.agent_session_scope import (
    agent_scope_enabled,
    require_session_events,
    require_session_scope,
    visible_sessions,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
    effective_admin,
    level_satisfies,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    background_session_titles_enabled,
    background_title_prompt,
    prepare_background_session_title,
    schedule_background_child_task_summary,
)
from omnigent.server.failed_status_diagnostics import (
    bound_runner_connection,
    failed_status_intake_attributes,
)
from omnigent.server.feature_flags import Feature, interrupt_sub_agents_enabled
from omnigent.server.host_registry import HostConnection, HostRegistry, RunnerExitReports
from omnigent.server.message_sender import session_sender_context
from omnigent.server.project_session_cleanup import guarded_launch_read
from omnigent.server.routes._auth_helpers import (
    SessionAccess,
    require_access_and_level_sync,
)
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    is_session_owner as _is_session_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._mac_chrome_input import (
    is_foreign_author,
    mac_chrome_on,
    mark_foreign_input,
    session_takes_only_owner_input,
    tree_tracked,
)
from omnigent.server.routes._sessions.common import (
    _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR,
    _ALLOWED_EVENT_TYPES,
    _APPROVAL_TYPE,
    _CLEAR_TYPE,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    _COMPACT_TYPE,
    _EXTERNAL_ACP_SUBAGENT_START_TYPE,
    _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE,
    _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
    _EXTERNAL_BACKGROUND_WORK_TYPE,
    _EXTERNAL_BTW_DISMISS_TYPE,
    _EXTERNAL_BTW_SIDECHAT_TYPE,
    _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
    _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE,
    _EXTERNAL_CODEX_SUBAGENT_START_TYPE,
    _EXTERNAL_COMPACTION_STATUS_TYPE,
    _EXTERNAL_COMPACTION_STATUS_VALUES,
    _EXTERNAL_CONVERSATION_ITEM_TYPE,
    _EXTERNAL_DEVIN_SUBAGENT_START_TYPE,
    _EXTERNAL_ELICITATION_RESOLVED_TYPE,
    _EXTERNAL_MCP_STARTUP_STATUS_VALUES,
    _EXTERNAL_MCP_STARTUP_TYPE,
    _EXTERNAL_MODEL_CHANGE_TYPE,
    _EXTERNAL_MODEL_OPTIONS_TYPE,
    _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
    _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
    _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
    _EXTERNAL_PULL_REQUESTS_TYPE,
    _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE,
    _EXTERNAL_SESSION_INTERRUPTED_TYPE,
    _EXTERNAL_SESSION_STATUS_TYPE,
    _EXTERNAL_SESSION_STATUS_VALUES,
    _EXTERNAL_SESSION_SUPERSEDED_TYPE,
    _EXTERNAL_SESSION_TITLE_TYPE,
    _EXTERNAL_SESSION_TODOS_TYPE,
    _EXTERNAL_SESSION_USAGE_TYPE,
    _EXTERNAL_SUBAGENT_START_TYPE,
    _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
    _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
    _INTERRUPT_LABEL_KEYS,
    _INTERRUPT_TYPE,
    _MCP_ELICITATION_TYPE,
    _RETRY_SESSION_TYPE,
    _RUN_IN_BACKGROUND_TYPE,
    _RUNNER_SESSION_INIT_TIMEOUT_S,
    _SLASH_COMMAND_TYPE,
    _SNAPSHOT_RUNNER_TIMEOUT_S,
    _STOP_SESSION_TYPE,
    _SUBAGENT_STATUS_TYPE,
    _intentional_stop_sessions,
    _interrupt_fence_runners,
    _interrupt_fenced_sessions,
    _lift_interrupt_fence,
    _logger,
    _next_status_intake,
    _pushed_model_options_cache,
    _session_active_response_cache,
    _session_last_applied_intake,
    _session_mcp_startup_cache,
    _session_sandbox_status_cache,
    _session_status_cache,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _TUI_INJECT_FORWARD_TIMEOUT_S,
    ManagedLaunchWaitTimeoutError,
    SessionLiveness,
    _apply_pending_policy_ask_writes,
    _await_settled_managed_launch,
    _background_task_delivery_status,
    _build_actor,
    _build_skill_slash_command_policy_body,
    _delete_session_tree_files,
    _dispatch_skill_slash_command_to_runner,
    _evaluate_output_policy,
    _extract_user_text_from_event,
    _filesystem_attachment_in_history,
    _filesystem_attachment_policy,
    _forward_session_change_to_runner,
    _get_runner_client,
    _get_runner_client_for_resource_access,
    _handle_external_session_todos,
    _is_codex_native_subagent,
    _is_devin_native_subagent,
    _launch_runner_on_host,
    _managed_launch_failed,
    _native_coding_agent_for_session,
    _owns_host_runner,
    _parse_background_tasks,
    _persist_deferred_wake_not_run_notice,
    _persist_external_acp_subagent_start,
    _persist_external_assistant_message,
    _persist_external_codex_approval_mode_change,
    _persist_external_codex_collaboration_mode_change,
    _persist_external_model_change,
    _persist_external_model_options,
    _persist_external_permission_mode_change,
    _persist_external_reasoning_effort_change,
    _persist_external_session_title,
    _persist_external_subagent_start,
    _persist_native_policy_notice,
    _persist_policy_deny_sentinel,
    _persist_session_status_error_labels,
    _prune_session_read_state,
    _publish_btw_sidechat,
    _publish_compaction_completed,
    _publish_compaction_failed,
    _publish_compaction_in_progress,
    _publish_elicitation_request_to_ancestors,
    _publish_elicitation_resolved,
    _publish_elicitation_resolved_to_ancestors,
    _publish_external_output_reasoning_delta,
    _publish_external_output_text_delta,
    _publish_external_tool_output_delta,
    _publish_input_deny_terminal,
    _publish_interrupted,
    _publish_mcp_startup,
    _publish_policy_deny,
    _publish_session_superseded,
    _publish_status,
    _query_host_runner_status,
    _remove_session_worktree_best_effort,
    _require_external_status_forward,
    _require_filesystem_attachment_harness,
    _resolve_harness,
    _response_agent_name_from_store,
    _RunnerForwardResult,
    _session_status_from_cache,
    _set_background_tasks,
    _set_background_work_running,
    _signal_harness_elicitation_resolved_by_id,
    _stop_session_via_runner,
    _stop_superseded_loops,
    _stream_live_events,
    _wait_for_runner_client,
    deferred_wake_actor_enforced,
    reconcile_orphaned_running_status,
    require_filesystem_attachment_runtime,
)
from omnigent.server.routes._sessions.orchestration import (
    WAKE_LABEL_KEYS,
    _await_exit_report,
    _best_effort_stop,
    _cancel_runner_relays,
    _child_session_summaries_from_conversations,
    _codex_side_chat_thread_id,
    _dispatch_session_event_to_runner,
    _enrich_terminal_status_with_subagent_output,
    _ensure_native_terminal_ready,
    _ensure_runner_relay_ready,
    _ensure_runner_session_initialized,
    _evaluate_input_policy,
    _evaluate_tool_call_policy,
    _heal_subagent_runner_binding_via_parent,
    _host_launch_failure_message,
    _mark_dispatch_in_flight,
    _may_relaunch_runner_of,
    _maybe_relaunch_managed_sandbox,
    _maybe_wake_stale_resumable_managed_sandbox,
    _native_pane_harness,
    _NativeTerminalCheck,
    _opens_codex_side_chat,
    _persist_external_antigravity_subagent_start,
    _persist_external_codex_subagent_start,
    _persist_external_conversation_item,
    _persist_external_conversation_items,
    _persist_external_devin_subagent_start,
    _persist_external_session_usage,
    _persist_host_launch_failure_turn,
    _persist_native_terminal_failure,
    _recover_side_chat_runner_via_source,
    _resolve_elicitation,
    _runner_live_on_another_replica_from_conversations,
    _session_is_moving,
    _side_chat_source_id,
    _stop_host_runner_intentionally,
    _wait_for_host_bound_runner_client,
    _wait_for_host_reconnect,
    ensure_runner_connected,
)
from omnigent.server.scheduled import session_triggers
from omnigent.server.scheduled.telemetry import start_fire_stage
from omnigent.server.schemas import (
    BackgroundTaskInfo,
    ConversationDeleted,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    ErrorDetail,
    McpServerStartup,
    SessionEventInput,
    SupersessionReason,
)
from omnigent.server.session_hooks import notify_stored_turn_end
from omnigent.server.session_live_state import (
    active_sub_agent_ids,
    forget_live_status,
    handoff_count,
    last_liveness_stamp,
    settle_pending_count_writes,
)
from omnigent.server.session_metadata_logging import log_session_metadata
from omnigent.server.session_orchestration import (
    peer_message_context,
    require_orchestration_source,
    resolved_forwards,
)
from omnigent.server.session_wake import start_session_wake, wake_due, wake_start_failures
from omnigent.server.startup_inputs import (
    InterruptContext,
    StartupDispatch,
    StartupInputContext,
    failed_managed_launch_reason,
    session_inputs,
)
from omnigent.server.subagent_activity import (
    native_subagent_terminal_status,
    record_subagent_activity,
)
from omnigent.session_event_batch import (
    MAX_SESSION_EVENT_BATCH_EVENTS,
    MAX_SESSION_EVENT_REQUEST_BYTES,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import (
    RUN_INTERRUPTED_AT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    runner_seen_is_fresh,
)
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import Host, host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.session_pull_request_store import UnreadablePullRequestsError
from omnigent.telemetry import emit as _tel_emit
from omnigent.telemetry.anon import anon_user_id as _tel_anon_user_id
from omnigent.telemetry.events import SessionDeletedEvent as _TelSessionDeletedEvent
from omnigent.telemetry.events import SessionStoppedEvent as _TelSessionStoppedEvent
from omnigent.telemetry.events import TurnEndEvent as _TelTurnEndEvent
from omnigent.telemetry.installation_id import get_installation_id as _get_installation_id
from omnigent.telemetry.request_headers import (
    INSTALLATION_ID_HEADER as _TEL_INSTALLATION_ID_HEADER,
)
from omnigent.telemetry.request_headers import (
    parse_installation_id_header as _tel_parse_installation_id,
)
from omnigent.tools.builtins.session_message import PEER_SEND_WAKE_WAIT_S, PEER_WAKE_RETRY_HEADER
from omnigent.tools.client_specified import parse_client_side_tool_specs
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    is_session_closed,
    title_without_closed_marker,
)

# The root labels a sub-agent's runner recovery reads: the closed marker, side-chat routing,
# and the requested host and recorded repositories a sandbox wake uses. Its access check
# reads no labels, and a host launch re-reads the row it launches.
_ROOT_RELAUNCH_LABEL_KEYS = (CLOSED_LABEL_KEY, *ROUTING_LABEL_KEYS, *WAKE_LABEL_KEYS)

# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_retry_recovery_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
# One shared Resume attempt per session, split by caller for side chats; see
# _retry_session_single_flight.
_RetryFlight = tuple[str, str | None]
_retry_recovery_tasks: WorkspaceScopedCache[_RetryFlight, asyncio.Task[dict[str, bool | str]]] = (
    WorkspaceScopedCache()
)
# POST /events types that arrive per streamed chunk — the harness echoing its
# own live output back. Their per-call audit row is pure noise (the content is
# already on the SSE-event logger), so the envelope is suppressed for them.
_STREAM_DELTA_EVENT_TYPES = frozenset(
    {
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
        _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
    }
)
_TRANSIENT_AUDIT_EVENT_TYPES = frozenset(
    {
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
        _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
        _EXTERNAL_SESSION_USAGE_TYPE,
        _EXTERNAL_PULL_REQUESTS_TYPE,
    }
)

_METADATA_OBSERVATION_EVENT_TYPES = frozenset(
    {
        "message",
        _SLASH_COMMAND_TYPE,
        _RETRY_SESSION_TYPE,
        _EXTERNAL_SESSION_STATUS_TYPE,
        _SUBAGENT_STATUS_TYPE,
    }
)


# Bounds the side-chat source walk; nested side chats rarely go past a few levels.
_MAX_SIDE_CHAT_SOURCE_DEPTH = 16
# Bound the running sub-agents one interrupt stops, how many it stops at once, and
# how long Stop waits for them before answering.
_MAX_CASCADED_INTERRUPTS = 64
_CASCADED_INTERRUPT_CONCURRENCY = 8
_CASCADED_INTERRUPT_WAIT_S = 5.0
# Cascades still running after their Stop answered.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_cascaded_interrupt_tasks: set[asyncio.Task[None]] = set()


def _relaunch_connect_timeout_s(*, acknowledged: bool) -> float:
    """Seconds a relaunch waits for its runner to connect.

    :param acknowledged: Whether the host confirmed it spawned the runner.
    :returns: The base relaunch budget (30 s), doubled for a confirmed spawn.
    """
    if acknowledged:
        return _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S * _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR
    return _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S


# Wire values the runner sends for deferred wakes (see ``subagent_work``).
_DEFERRED_WAKE_ORIGIN = "deferred_wake"
_DEFERRED_WAKE_NOT_RUN_KEY = "actor_without_edit"


def _is_batchable_external_item(event: SessionEventInput) -> bool:
    """
    Whether a batch entry can skip :func:`_post_event_impl` and be appended
    with its neighbors, which is the shape the claude-native forwarder posts.

    User messages and shell inputs need pending-input settlement; slash commands
    need title seeding. Entries carrying ``created_by`` or ``tools`` also stay
    per-entry so their validation is not duplicated here.
    """
    if (
        event.type != _EXTERNAL_CONVERSATION_ITEM_TYPE
        or event.created_by is not None
        or event.tools
    ):
        return False
    item_type = event.data.get("item_type")
    item_data = event.data.get("item_data")
    is_user_message = (
        item_type == "message" and isinstance(item_data, dict) and item_data.get("role") == "user"
    )
    is_shell_input = (
        item_type == "terminal_command"
        and isinstance(item_data, dict)
        and item_data.get("kind") == "input"
    )
    return item_type != "slash_command" and not is_user_message and not is_shell_input


def _rejected_reply(item_id: str, reason: str) -> dict[str, Any]:
    """The accepted reply for a message consumed into a turn that failed before any harness
    ran: it is queued, with its item, and ``rejected`` with the reason, so a sender that
    needs the prompt to run (the composer's /loop first run) doesn't count it as sent."""
    return {"queued": True, "item_id": item_id, "rejected": True, "reason": reason}


_PARENT_HAS_NO_RUNNER = "parent_has_no_runner"


async def _parent_has_no_runner_to_notify(
    child: Conversation,
    runner_result: _RunnerForwardResult | None,
    conversation_store: ConversationStore,
) -> bool:
    """
    Whether a sub-agent's terminal status has no parent runner to wake.

    The child's runner answers ``missing_parent_inbox`` when it holds no inbox
    for the parent. If the parent currently has no runner binding, no runner
    holds that inbox. The status is stored, and the child's runner keeps the
    result to hand over if the parent's inbox is later created there. A parent
    bound to a runner may still get its inbox (on another runner, or after
    re-initialization), so that case stays an error.

    :param child: The sub-agent conversation whose status was forwarded.
    :param runner_result: The child's runner's answer, or ``None`` if unreached.
    :param conversation_store: Store used to read the parent's binding.
    :returns: ``True`` only for a ``missing_parent_inbox`` answer about a
        parent with no runner binding.
    """
    if runner_result is None or runner_result.status_code != 503:
        return False
    try:
        answer = json.loads(runner_result.body)
    except ValueError:
        return False
    if (
        not isinstance(answer, dict)
        or answer.get("error") != "subagent_delivery_not_confirmed"
        or answer.get("reason") != "missing_parent_inbox"
        or child.parent_conversation_id is None
    ):
        return False
    # Only the binding is needed, so skip the parent's labels.
    parent = await asyncio.to_thread(
        conversation_store.get_conversation, child.parent_conversation_id, label_keys=()
    )
    return parent is not None and parent.runner_id is None


def _event_body_too_large() -> HTTPException:
    """Build the shared error for an oversized session-event request."""
    return HTTPException(
        status_code=400,
        detail="session event request exceeds the 10 MiB limit",
    )


class _SessionStreamResponse(StreamingResponse):
    """Close the session generator even when streaming ends during a send."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await cast(AsyncGenerator[str, None], self.body_iterator).aclose()


class _SessionEventBodyLimitRoute(APIRoute):
    """Reject oversized event bodies before FastAPI parses them."""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Enforce the encoded request limit from headers and ASGI chunks."""
        if scope["type"] != "http":
            await super().handle(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared_bytes = int(content_length)
            except ValueError:
                declared_bytes = 0
            if declared_bytes > MAX_SESSION_EVENT_REQUEST_BYTES:
                raise _event_body_too_large()

        received_bytes = 0

        async def receive_bounded() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > MAX_SESSION_EVENT_REQUEST_BYTES:
                    raise _event_body_too_large()
            return message

        await super().handle(scope, receive_bounded, send)


def _retry_recovery_lock(session_id: str) -> asyncio.Lock:
    """Return the process-local lock coordinating one session's retry."""
    lock = _retry_recovery_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _retry_recovery_locks[session_id] = lock
    return lock


def _evict_retry_recovery_task(
    flight: _RetryFlight,
    completed_task: asyncio.Task[dict[str, bool | str]],
) -> None:
    """Evict a settled retry task without disturbing a newer attempt."""
    if _retry_recovery_tasks.get(flight) is completed_task:
        _retry_recovery_tasks.pop(flight, None)
    if not completed_task.cancelled():
        completed_task.exception()


async def _raise_if_runner_on_another_replica(
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
) -> Host | None:
    """
    Re-address a routing miss instead of treating the runner as gone.

    A runner tunnel registers on the replica holding its host, so a bound
    runner whose tunnel is absent here while that host is live elsewhere means
    the request landed on the wrong replica. That holds for a sub-agent child
    too: it is served by its host-bound ancestor's runner (see
    :func:`routing_host_id`). Raising ``WRONG_REPLICA`` makes the client
    re-address rather than heal or relaunch against this replica's registry.

    :param conv: Session row whose runner client could not be resolved here.
    :param app_state: ``request.app.state`` — supplies the host registry and
        the host store.
    :param conversation_store: Store used to resolve a sub-agent's ancestors.
    :returns: The routing host's row when it was read, because it has no tunnel here.
    :raises WrongReplicaError: When the routing host is live on another
        replica.
    """
    host_registry = getattr(app_state, "host_registry", None)
    host_store = getattr(app_state, "host_store", None)
    if host_registry is None or host_store is None:
        return None
    host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
    if host_id is None or host_registry.get(host_id) is not None:
        return None
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is not None and host_is_live(host):
        raise WrongReplicaError("session runner is on another replica", host_id=host_id)
    return host


async def _raise_if_runner_re_tunnelled_to_another_replica(
    session_id: str,
    runner_id: str | None,
    conversation_store: ConversationStore,
) -> None:
    """
    Re-address a rollout miss where the runner re-tunnelled to a sibling replica.

    Re-reads runner liveness after the connect waits and raises ``WRONG_REPLICA``
    only when the row's binding is unchanged and its ``runner_last_seen`` is
    fresh and newer than this process's own last write — i.e. a sibling replica
    the runner reconnected to during a rollout. The host-level
    :func:`_raise_if_runner_on_another_replica` can miss this window because the
    host's liveness has not re-settled when the message lands; the runner stamp
    settles first.

    Bounded worst case: if the replica that held the tunnel died ungracefully
    (no ``clear_runner_liveness``) and the runner did not reconnect anywhere,
    the stale stamp stays fresh for up to ``RUNNER_LIVENESS_TTL_S``; callers
    retry on ``WRONG_REPLICA`` for that window before the real failure surfaces.

    :param session_id: Session/conversation identifier.
    :param runner_id: Runner id being classified (captured before the wait).
    :param conversation_store: Store used to re-read the fresh runner stamp.
    :raises WrongReplicaError: When the bound runner's liveness stamp is fresh
        evidence written by another replica, naming the session's routing host.
    :raises OmnigentError: ``WRONG_REPLICA`` for the same miss when no host is
        bound anywhere in the session's chain.
    """
    if runner_id is None:
        return
    fresh = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if fresh is None:
        return
    # Reuse the shared freshness+binding classifier: it only counts the row when
    # it is still bound to ``runner_id`` (a concurrent relaunch rebinds without
    # clearing the stamp) and the stamp is fresh and newer than this replica's
    # own last write — i.e. written by a live sibling.
    if _runner_live_on_another_replica_from_conversations(
        [fresh], runner_id, last_liveness_stamp(runner_id)
    ):
        host_id = await asyncio.to_thread(routing_host_id, fresh, conversation_store)
        if host_id is not None:
            raise WrongReplicaError(
                "session runner re-tunnelled to another replica", host_id=host_id
            )
        raise OmnigentError(
            "session runner re-tunnelled to another replica; retry",
            code=ErrorCode.WRONG_REPLICA,
        )


async def _session_offline_host_id(
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
) -> str | None:
    """
    Return the session's user-run routing host when it has no live tunnel.

    Called after a send found no runner to use and the host never took a
    launch. A host that is not connected cannot start a runner, so the failure
    is an offline host rather than a runner that failed to start. Managed
    sandboxes are excluded (the server wakes those itself and the user cannot
    start them), as is a host whose row still reads live, which can only be
    connected to another replica.

    Side chats and sub-agents can inherit their host from an ancestor, so the
    routing host is authoritative rather than only ``conv.host_id``.

    :param conv: The session row whose send failed.
    :param app_state: ``request.app.state`` — supplies the host registry and
        the host store.
    :param conversation_store: Store used to resolve an inherited routing host.
    :returns: The offline user-run host id, or ``None`` when the session has no
        such host.
    """
    host_id = conv.host_id
    if host_id is None:
        host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
    if host_id is None:
        return None
    host_registry = getattr(app_state, "host_registry", None)
    if host_registry is None or host_registry.get(host_id) is not None:
        return None
    host_store = getattr(app_state, "host_store", None)
    if host_store is None:
        return host_id
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is None or host.sandbox_provider is not None or host_is_live(host):
        return None
    return host_id


def _host_offline_message() -> str:
    """Return the failure text for a send that found its session's host offline."""
    return (
        "The host for this session is offline. "
        f"Start it with `{cli_invocation()} host` (or reconnect it) and send the message again."
    )


def _hostless_runner_gone_message(
    conv: Conversation, agent: NativeCodingAgent | None, *, side_chat: bool = False
) -> str:
    """Return the refusal text for a send whose host-less runner is gone.

    :param conv: The session that owns the runner: the session itself, or the
        source session of a side chat.
    :param agent: The owner's native coding agent, or ``None`` when unknown.
    :param side_chat: Whether the send was to a side chat of ``conv``.
    :returns: The user-facing refusal text.
    """
    message = "No host can restart this session's runner, so your message was not sent."
    if side_chat:
        message = (
            "This side chat runs on its source session's runner, and no host can "
            "restart it, so your message was not sent."
        )
    if agent is None:
        return f"{message} Resume the session from the machine that ran it."
    return (
        f"{message} Resume it from the machine that ran it with "
        f"`{cli_invocation()} {agent.key} --resume {conv.id}`, then send the message again."
    )


async def _unrecoverable_side_chat_source(
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> Conversation | None:
    """Return a side chat's source session when its runner is still unreachable.

    Called after side-chat recovery found no runner. The source's binding then
    decides how the send fails: a host-less source can't be relaunched, and a
    source whose host is offline waits for that host.

    :param conv: The session whose send found no runner.
    :param conversation_store: Store used to read the source session.
    :param runner_router: Router used to check the source's runner.
    :returns: The source session, or ``None`` when ``conv`` is not a side chat,
        the source is gone, or the source's runner is reachable.
    """
    source_id = _side_chat_source_id(conv)
    if source_id is None:
        return None
    source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if source is None:
        return None
    if await _get_runner_client(source_id, runner_router, conversation=source) is not None:
        return None
    return source


# A client that keeps a refused message and resends it later (host offline, sandbox
# starting) sets this header; the server then refuses instead of recording a failed turn.
HOST_OFFLINE_HOLD_HEADER = "x-omnigent-hold-when-host-offline"


def _client_holds_host_offline_sends(headers: Mapping[str, str]) -> bool:
    """Report whether the posting client keeps a refused message and resends it later."""
    return headers.get(HOST_OFFLINE_HOLD_HEADER, "").lower() == "on"


def _host_offline_hold_message() -> str:
    """Return the refusal text for a send the client holds until the host reconnects."""
    return "The host for this session is offline. Your message will be sent when it reconnects."


def _peer_wake_wait_s(peer_message: bool, headers: Mapping[str, str]) -> float | None:
    """Return the short wake wait for a peer send whose sender retries that 503, else ``None``.

    Only the retry header selects the short wait. A hold-only sender (an older runner
    with a 60 s budget) keeps the full rendezvous wait, since it cannot retry in time.
    """
    retries_short_wait = headers.get(PEER_WAKE_RETRY_HEADER, "").lower() == "on"
    if peer_message and _client_holds_host_offline_sends(headers) and retries_short_wait:
        return PEER_SEND_WAKE_WAIT_S
    return None


def _sandbox_starting_message(provider_hint: str | None) -> str:
    """Return the refusal text for a held send whose sandbox is still starting.

    It promises no resend: not every client that sends the hold header resends.
    """
    if provider_hint:
        return (
            "The session's sandbox is still starting; its host has not connected to the "
            f"server — {provider_hint}"
        )
    return "The session's sandbox is still starting; try again shortly."


async def _await_managed_launch_for_send[LaunchResult](
    launch_wait: Awaitable[LaunchResult], *, headers: Mapping[str, str]
) -> LaunchResult:
    """
    Await a managed-launch rendezvous; for a client that holds sends, map a wait that
    ran out on a launch still running to ``sandbox_starting``.

    :param launch_wait: The rendezvous to await.
    :param headers: The message POST's headers, which say whether the client holds sends.
    :returns: The rendezvous result.
    :raises OmnigentError: 503 ``sandbox_starting`` when the client holds sends and the
        rendezvous timed out; otherwise the rendezvous error, unchanged.
    """
    try:
        return await launch_wait
    except ManagedLaunchWaitTimeoutError as timeout:
        # Only the timeout converts: a launch that failed keeps its own error.
        if not _client_holds_host_offline_sends(headers):
            raise
        raise OmnigentError(
            _sandbox_starting_message(timeout.provider_hint), code=ErrorCode.SANDBOX_STARTING
        ) from None


def _refuse_offline_host_send(
    *,
    headers: Mapping[str, str],
    session_id: str,
    runner_id: str | None,
    host_id: str,
    waited_s: float,
) -> Never:
    """Refuse an unconsumed send using the caller's supported retry contract."""
    client_holds = _client_holds_host_offline_sends(headers)
    outcome = "host_offline_held" if client_holds else "host_offline_refused"
    _logger.info(
        "Host %s is offline; refusing the send for session %s",
        host_id,
        session_id,
        extra=debug_event(
            "runner_client_wait",
            session_id=session_id,
            runner_id=runner_id,
            host_id=host_id,
            outcome=outcome,
            attempts=0,
            waited_s=round(waited_s, 3),
        ),
    )
    if client_holds:
        raise OmnigentError(_host_offline_hold_message(), code=ErrorCode.HOST_OFFLINE)
    raise OmnigentError(_host_offline_message(), code=ErrorCode.RUNNER_UNAVAILABLE)


async def _resume_codex_side_chat(
    *,
    request: Request,
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> Conversation:
    """Use a live side thread or restore it through its parent."""
    from omnigent.harnesses.claude_native.bridge import url_component

    if (
        conv.parent_conversation_id is not None
        and conv.runner_id is not None
        and not is_session_closed(conv.labels, conv.title, conversation_id=conv.id)
    ):
        parent = await asyncio.to_thread(
            conversation_store.get_conversation, conv.parent_conversation_id
        )
        if (
            parent is not None
            and parent.runner_id == conv.runner_id
            and await _get_runner_client(parent.id, runner_router, conversation=parent) is not None
        ):
            return conv
    runner_client, conv = await _recover_side_chat_runner_via_source(
        conv,
        request=request,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
        raise_host_refusal=True,
    )
    if runner_client is None:
        raise OmnigentError(
            "No runner is available to resume this side chat.", code=ErrorCode.RUNNER_UNAVAILABLE
        )
    if not is_session_closed(conv.labels, conv.title, conversation_id=conv.id):
        return conv
    assert conv.parent_conversation_id is not None
    await _recover_retry_session(
        request=request,
        session_id=conv.parent_conversation_id,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
    )
    # Parent initialization can advance its runner generation.
    runner_client, conv = await _recover_side_chat_runner_via_source(
        conv,
        request=request,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
        raise_host_refusal=True,
    )
    if runner_client is None:
        raise OmnigentError(
            "The side chat's runner changed while reconnecting. Try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    assert conv.parent_conversation_id is not None
    try:
        response = await runner_client.post(
            f"/v1/sessions/{url_component(conv.parent_conversation_id)}/events",
            json={"type": "codex_side_chat_resume", "codex_side_session_id": conv.id},
        )
    except (httpx.HTTPError, ConnectionError, TimeoutError) as exc:
        raise OmnigentError(
            "The side chat could not reconnect to its runner. Try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    resumed = response.status_code == 200 and payload.get("resumed") is True
    if response.status_code >= 400:
        from omnigent.server.routes._sessions.orchestration import _codex_side_chat_runner_error

        raise _codex_side_chat_runner_error(response)
    if not resumed:
        raise OmnigentError(
            "This runner cannot resume side chats. Update the host and restart the session.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if is_session_closed(conv.labels, conv.title, conversation_id=conv.id):
        if conv.title != title_without_closed_marker(conv.title, conversation_id=conv.id):
            await asyncio.to_thread(
                conversation_store.update_conversation,
                conv.id,
                title=title_without_closed_marker(conv.title, conversation_id=conv.id),
            )
        await asyncio.to_thread(conversation_store.delete_label, conv.id, CLOSED_LABEL_KEY)
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
        if refreshed is None:
            raise _session_not_found()
        conv = refreshed
    return conv


async def _reattach_subagent_runner(
    conv: Conversation,
    *,
    app_state: Any,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
    raise_host_refusal: bool = False,
    request: Any = None,
) -> httpx.AsyncClient | None:
    from omnigent.server.child_session_recovery import _restorable

    tunnel_registry = getattr(app_state, "tunnel_registry", None)
    root_id = conv.root_conversation_id
    if (
        conv.host_id is not None
        or not root_id
        or root_id == conv.id
        or _side_chat_source_id(conv) is not None
    ):
        return await _heal_subagent_runner_binding_via_parent(
            conv, runner_router, tunnel_registry, conversation_store
        )
    # The heal reads ancestors with the labels a relaunch needs, so the root is read once.
    ancestry: dict[str, Conversation | None] = {}
    client = await _heal_subagent_runner_binding_via_parent(
        conv,
        runner_router,
        tunnel_registry,
        conversation_store,
        ancestry=ancestry,
        label_keys=_ROOT_RELAUNCH_LABEL_KEYS,
    )
    if client is not None:
        return client
    if root_id in ancestry:
        root = ancestry[root_id]
    else:
        root = await asyncio.to_thread(
            conversation_store.get_conversation, root_id, label_keys=_ROOT_RELAUNCH_LABEL_KEYS
        )
    if (
        root is None
        or not _restorable(root)
        or not await _may_relaunch_runner_of(
            root_id,
            conversation_store=conversation_store,
            user_id=user_id,
            permission_store=permission_store,
            source=root,
        )
    ):
        return None
    root_client, root = await ensure_runner_connected(
        session_id=root_id,
        conv=root,
        app_state=app_state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        raise_host_refusal=raise_host_refusal,
        request=request,
    )
    if root_client is None:
        return None
    # The wake returns the root's current binding, which the heal reuses.
    return await _heal_subagent_runner_binding_via_parent(
        conv, runner_router, tunnel_registry, conversation_store, ancestry={root_id: root}
    )


async def _recover_retry_session(
    *,
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> dict[str, bool | str]:
    """Recover runner/terminal readiness without creating transcript input."""
    await require_session_scope(request, session_id)
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None:
        raise _session_not_found()

    original_runner_id = conv.runner_id
    runner_client = await _get_runner_client(session_id, runner_router)
    was_connected = runner_client is not None
    runner_relaunched = False
    terminal_ready_from_init = False
    if runner_client is None:
        await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        runner_client, conv = await ensure_runner_connected(
            session_id=session_id,
            conv=conv,
            request=request,
            app_state=request.app.state,
            conversation_store=conversation_store,
            runner_router=runner_router,
            raise_host_refusal=True,
        )
        if (
            runner_client is None
            and conv.kind == "sub_agent"
            and _side_chat_source_id(conv) is None
        ):
            runner_client = await _reattach_subagent_runner(
                conv,
                app_state=request.app.state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
                raise_host_refusal=True,
                request=request,
            )
            if runner_client is not None:
                # The heal changes only the runner binding; the labels read above still hold.
                refreshed = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id, label_keys=()
                )
                if refreshed is None:
                    raise _session_not_found()
                conv = replace(refreshed, labels=conv.labels)
        if runner_client is None:
            runner_client, conv = await _recover_side_chat_runner_via_source(
                conv,
                request=request,
                app_state=request.app.state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
                raise_host_refusal=True,
            )
        if runner_client is None:
            raise OmnigentError(
                "No runner is available to recover this session.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        runner_relaunched = conv.runner_id != original_runner_id
    startup = session_inputs(request.app)
    saved_inputs = (
        await asyncio.to_thread(conversation_store.list_pending_inputs, session_id)
        if startup
        else []
    )
    terminal_ready_from_init = await _ensure_runner_session_initialized(
        session_id,
        conv,
        runner_client,
        conversation_store,
        initializer=getattr(request.app.state, "runner_session_initializer", None),
        suppress_recovery_turn=was_connected or bool(saved_inputs),
        require_success=True,
        trigger="retry_session",
    )

    if await _NativeTerminalCheck()(conv):
        # A cached init response cannot prove that a connected runner's pane still exists.
        if was_connected or not terminal_ready_from_init:
            terminal_outcome = await _ensure_native_terminal_ready(
                runner_client,
                session_id,
                conv,
                persist_resource_event=False,
                runner_router=runner_router,
            )
            if terminal_outcome.error is not None:
                raise OmnigentError(
                    terminal_outcome.error.message,
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )
        return {
            "queued": False,
            "recovered": True,
            "recovery": "runner_relaunched" if runner_relaunched else "native_terminal_ready",
        }

    if runner_relaunched:
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )
        return {"queued": False, "recovered": True, "recovery": "runner_relaunched"}

    return {"queued": False, "recovered": False, "recovery": "already_connected"}


async def _retry_session_single_flight(
    *,
    request: Request,
    session_id: str,
    conversation: Conversation | None,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> dict[str, bool | str]:
    """Share one in-flight recovery attempt across concurrent callers.

    A side chat's recovery depends on the caller's access to its source and
    ownership of the source's runner, and a sub-agent's on the caller's access
    to its root, so each is shared only by one caller's concurrent requests.
    """
    per_caller = conversation is not None and (
        conversation.kind == "sub_agent" or _side_chat_source_id(conversation) is not None
    )
    flight: _RetryFlight = (session_id, user_id if per_caller else None)
    lock = _retry_recovery_lock(session_id)
    async with lock:
        task = _retry_recovery_tasks.get(flight)
        if task is None:
            task = asyncio.create_task(
                _recover_retry_session(
                    request=request,
                    session_id=session_id,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    user_id=user_id,
                    permission_store=permission_store,
                )
            )
            _retry_recovery_tasks[flight] = task
            task.add_done_callback(
                lambda completed_task: _evict_retry_recovery_task(flight, completed_task)
            )
    return await asyncio.shield(task)


class _RunnerNotBoundError(OmnigentError):
    """A runner sent events for a session that is now bound to another runner."""


@dataclass(frozen=True)
class _RunnerEventContext:
    """Authenticated tunnel identity for runner-originated external events."""

    app: Any
    headers: Headers
    user_id: str | None
    runner_id: str


_RUNNER_EVENT_TYPES = frozenset(
    {
        _EXTERNAL_CONVERSATION_ITEM_TYPE,
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_SESSION_STATUS_TYPE,
        _EXTERNAL_SESSION_USAGE_TYPE,
        _EXTERNAL_PULL_REQUESTS_TYPE,
    }
)


# Inputs that can start a turn: each counts as in flight until its request
# ends, and is refused while ``/clear`` moves the session.
_TURN_STARTING_EVENT_TYPES = frozenset({"message", "session_message", _SLASH_COMMAND_TYPE})
# Also given ``in_flight``: a claude-sdk ``/compact`` runs a harness turn.
_IN_FLIGHT_EVENT_TYPES = _TURN_STARTING_EVENT_TYPES | {_COMPACT_TYPE}


def _has_attachment_block(content: object) -> bool:
    """Return whether message *content* carries an image or file block."""
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
        for block in content
    )


def _legacy_side_chat_attachment(
    content: object,
    session_id: str,
    file_store: FileStore | None,
    artifact_store: ArtifactStore | None,
) -> bool:
    """Old Codex executors interpret a lone text attachment as a slash command."""
    from omnigent.harnesses.codex_native.side_chat import side_chat_question_from_text

    if not isinstance(content, list):
        return False
    blocks = [block for block in content if isinstance(block, dict)]
    if any(
        block.get("type") == "input_image"
        or (
            block.get("type") in {"text", "input_text"}
            and isinstance(block.get("text"), str)
            and block["text"]
        )
        for block in blocks
    ):
        return False
    if file_store is not None and artifact_store is not None:
        try:
            blocks = _resolve_message_content(
                blocks,
                file_store,
                artifact_store,
                session_id=session_id,
                defer_filesystem_files=True,
            )
        except (ValueError, KeyError) as exc:
            raise OmnigentError(
                "Could not read the attachment", code=ErrorCode.INVALID_INPUT
            ) from exc
    texts = []
    for block in blocks:
        if block.get("type") != "input_file":
            continue
        data = block.get("file_data")
        if not isinstance(data, str):
            return False
        try:
            parsed = parse_data_uri(data)
            if not parsed.mime_type.startswith("text/"):
                return False
            text = base64.b64decode(parsed.base64_payload).decode("utf-8", errors="replace")
        except (ValueError, binascii.Error):
            return False
        if text:
            texts.append(text)
    return len(texts) == 1 and side_chat_question_from_text(texts[0]) is not None


def register_events_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    host_registry: HostRegistry | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
    register_runner_ingest: Callable[[Callable[..., Awaitable[EventAckFrame]]], None]
    | None = None,
    register_startup_dispatch: Callable[[StartupDispatch], None] | None = None,
    clear_session_into_fresh_session: Callable[
        [Request, Conversation, Callable[[], Awaitable[None]]], Awaitable[str]
    ]
    | None = None,
    register_role_session_stop: Callable[[Callable[[Request, str, str], Awaitable[None]]], None]
    | None = None,
    register_session_interrupt: Callable[..., None] | None = None,
) -> None:
    """Register the events, stream, and delete routes on router.

    :param clear_session_into_fresh_session: Continues a claude-sdk session in
        a fresh session on ``/clear`` and returns its id; ``None`` leaves
        claude-sdk ``/clear`` unsupported.
    :param register_role_session_stop: Receives the ordinary owner Stop lifecycle
        for in-process Factory role replacement.
    """

    event_router = APIRouter(route_class=_SessionEventBodyLimitRoute)

    def _has_bound_runner_authority(
        request: Request | _RunnerEventContext | StartupInputContext, conv: Any
    ) -> bool:
        if isinstance(request, _RunnerEventContext):
            return conv.runner_id == request.runner_id
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if not token:
            return False
        runner_id = getattr(conv, "runner_id", None)
        return isinstance(runner_id, str) and token_bound_runner_id(token) == runner_id

    def _reporting_runner_id(
        request: Request | _RunnerEventContext | StartupInputContext,
    ) -> str | None:
        """Return the runner that sent *request*, or ``None`` for a non-runner caller."""
        if isinstance(request, _RunnerEventContext):
            return request.runner_id
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        return token_bound_runner_id(token) if token else None

    def _has_runner_created_by_authority(
        request: Request | _RunnerEventContext | StartupInputContext, conv: Any
    ) -> bool:
        if isinstance(request, _RunnerEventContext):
            return _has_bound_runner_authority(request, conv)
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if token and runner_tunnel_tokens is not None and token in runner_tunnel_tokens:
            return True
        return _has_bound_runner_authority(request, conv)

    async def _without_claimed_runtime_origin(
        request: Request | _RunnerEventContext | StartupInputContext, conv: Any, body: Any
    ) -> Any:
        """Where sender context is on, only the bound runner's transcript keeps the runtime origin."""
        item_data = body.data.get("item_data")
        cleaned = without_runtime_origin(item_data)
        if (
            cleaned is item_data
            or _has_runner_created_by_authority(request, conv)
            or not await session_sender_context(request.app, conv)
        ):
            return body
        return body.model_copy(update={"data": {**body.data, "item_data": cleaned}})

    async def _authorized_conversation(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        *,
        external_transcript: bool = False,
        loaded: Conversation | None = None,
        label_keys: tuple[str, ...] | None = None,
        acting_user_id: str | None = None,
        ancestry: dict[str, Conversation | None] | None = None,
    ) -> tuple[str | None, Any]:
        """Authorize event writes, reserving transcripts for owners and bound runners. The
        access check collects the rows it reads in *ancestry*."""
        user_id = acting_user_id or (
            request.user_id
            if isinstance(request, (_RunnerEventContext, StartupInputContext))
            else _get_user_id(request, auth_provider)
        )
        authority_id = user_id
        if isinstance(request, StartupInputContext) and request.factory_source_session_id:
            from omnigent.factory.access import agent_caller
            from omnigent.server.factory_turn_cap import effective_level_cap, enabled

            factory = getattr(request.app.state, "factory", None)
            project = None
            if factory is not None and factory.may_be_enabled():
                target = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id, label_keys=()
                )
                if target is not None and target.project_id:
                    project = await asyncio.to_thread(factory.project, target.project_id)
            if (
                factory is not None
                and project is not None
                and await asyncio.to_thread(factory.project_active, project)
            ):
                source = await asyncio.to_thread(
                    conversation_store.get_conversation, request.factory_source_session_id
                )
                if source is None or source.project_id != project.id:
                    raise _session_not_found()
                caller = await asyncio.to_thread(
                    agent_caller,
                    factory,
                    project,
                    request.factory_source_session_id,
                    user_id,
                    require_current_role=True,
                    conversation=source,
                )
                caps_enabled = enabled(request.app, project.user_id)
                cap = effective_level_cap(source.labels, forwarded=caps_enabled)
                if (cap is not None or request.factory_level_cap is not None) and not caps_enabled:
                    raise OmnigentError(
                        "The source session's cap cannot be preserved", code=ErrorCode.FORBIDDEN
                    )
                if caller.level < LEVEL_EDIT:
                    raise OmnigentError(
                        "This needs Editor access to the project", code=ErrorCode.FORBIDDEN
                    )
                if cap is not None:
                    request.factory_level_cap = min(cap, request.factory_level_cap or cap)
                authority_id = caller.principal_id
        conv = loaded
        if external_transcript:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
            if isinstance(request, _RunnerEventContext) and conv.runner_id != request.runner_id:
                raise _RunnerNotBoundError(
                    "session is not bound to this runner", code=ErrorCode.FORBIDDEN
                )
            if _has_bound_runner_authority(request, conv):
                return user_id, conv
        access = await _require_access_and_level(
            authority_id,
            session_id,
            LEVEL_OWNER if external_transcript else LEVEL_EDIT,
            permission_store,
            conversation_store,
            label_keys=label_keys,
            loaded=loaded,
            ancestry=request.ancestry if isinstance(request, InterruptContext) else ancestry,
        )
        conv = access.conversation or conv
        if conv is None:
            conv = (
                await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if label_keys is None
                else await asyncio.to_thread(
                    conversation_store.get_conversation, session_id, label_keys=label_keys
                )
            )
            if conv is None:
                raise _session_not_found()
        if isinstance(request, _RunnerEventContext) and conv.runner_id != request.runner_id:
            raise _RunnerNotBoundError(
                "session is not bound to this runner", code=ErrorCode.FORBIDDEN
            )
        return user_id, conv

    async def _mark_foreign_mac_chrome_input(
        connection: Any,
        conv: Any,
        user_id: str | None,
        *,
        peer_source: Any,
        author: str | None,
        author_foreign: bool | None = None,
        source_reads: tuple[dict[str, Any], dict[str, Any]] | None = None,
    ) -> None:
        """Mark the session if this turn-starting input, posted as its owner, isn't theirs.

        A person other than the owner is marked for any write by
        :class:`ForeignSessionWriteMiddleware`. This catches what arrives with the
        owner's identity: a runner-attributed author who isn't the owner, or a peer
        message from a session that couldn't drive the owner's Mac Chrome itself. Only a
        tracked tree is marked, whatever ``chrome_browser`` reads for this request.

        While Mac Chrome is off, a peer message into a tracked tree marks it without
        walking the source's sharing, so the off path reads no grant page.

        :param conv: The session, read with all labels.
        :param author_foreign: ``False`` when the author's access check already showed they
            own the tree, so their grant isn't read again; otherwise it's read fresh.
        :param source_reads: The rows and owner grants the peer source's check already read
            in this request, so its provenance check doesn't read them again.
        """
        if (peer_source is None and author is None) or not await asyncio.to_thread(
            tree_tracked, conv, conversation_store
        ):
            return
        reason: str | None = None
        if peer_source is not None and not mac_chrome_on(connection):
            reason = f"session {peer_source.id}, while Mac Chrome was off"
        elif peer_source is not None:
            if await asyncio.to_thread(
                is_foreign_author,
                user_id,
                conv,
                multi_user=auth_provider is not None,
                permission_store=permission_store,
            ) or not await asyncio.to_thread(
                session_takes_only_owner_input,
                peer_source.id,
                user_id,
                multi_user=auth_provider is not None,
                conversation_store=conversation_store,
                permission_store=permission_store,
                # A copy: rows this walk reads carry only the labels it needs.
                conversation_cache=dict(source_reads[0]) if source_reads else {},
                grant_cache=source_reads[1] if source_reads else None,
            ):
                reason = f"session {peer_source.id}"
        elif author is not None and (
            author_foreign
            if author_foreign is not None
            else await asyncio.to_thread(
                is_foreign_author,
                author,
                conv,
                multi_user=auth_provider is not None,
                permission_store=permission_store,
            )
        ):
            reason = "someone other than its owner"
        if reason is not None:
            await mark_foreign_input(conversation_store, conv, reason=reason)

    async def _delta_run_authorization(
        request: Request | _RunnerEventContext,
        session_id: str,
        event: SessionEventInput,
        previous: tuple[str | None, Any] | None,
    ) -> tuple[str | None, Any] | None:
        """Reuse access only within one consecutive run of transient deltas."""
        if event.type not in _STREAM_DELTA_EVENT_TYPES:
            return None
        if previous is not None:
            return previous
        return await _authorized_conversation(request, session_id, label_keys=())

    @event_router.post("/sessions/{session_id}/recovery/admit", include_in_schema=False)
    async def admit_recovery_turn(
        request: Request,
        session_id: str,
        recovery_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, bool]:
        _, conv = await _authorized_conversation(request, session_id, external_transcript=True)
        reporting_runner = _reporting_runner_id(request)
        if reporting_runner is not None and reporting_runner != conv.runner_id:
            raise OmnigentError("session is not bound to this runner", code=ErrorCode.FORBIDDEN)
        recoverer = getattr(request.app.state, "host_session_recoverer", None)
        admitted = recoverer is not None and await asyncio.to_thread(
            recoverer.admit_turn, session_id, recovery_id
        )
        return {"admitted": admitted}

    @event_router.post(
        "/sessions/{session_id}/events",
        # Internal event ingestion — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def post_event(
        request: Request,
        session_id: str,
        body: SessionEventInput | list[SessionEventInput],
    ) -> dict[str, bool | str] | list[dict[str, bool | str]]:
        """
        Route entry for :func:`_post_event_impl`.

        A single object preserves the existing API. A top-level JSON array is
        processed in order and returns one acknowledgement per event when all
        entries succeed. Batch execution is not atomic: if an entry fails,
        earlier entries remain applied, later entries are not attempted, and
        the error response does not include acknowledgements from earlier
        entries. Messages count as in flight for the whole request, including
        runner launch.
        """
        return await _post_events(request, session_id, body, http_status=202)

    async def _post_events(
        request: Request,
        session_id: str,
        body: SessionEventInput | list[SessionEventInput],
        *,
        http_status: int | None = None,
    ) -> dict[str, bool | str] | list[dict[str, bool | str]]:
        """The events route's work. A caller other than the route has no response of its own."""
        from omnigent.tools.builtins.session_message import (
            INVALID_SESSION_MESSAGE_TARGET,
            SESSION_MESSAGE_ROUTER_ALIASES,
        )

        manager_alias = session_id in SESSION_MESSAGE_ROUTER_ALIASES
        if manager_alias:
            if isinstance(body, list) or body.type != "session_message":
                raise OmnigentError(INVALID_SESSION_MESSAGE_TARGET, code=ErrorCode.INVALID_INPUT)
            from omnigent.server.session_orchestration import resolve_manager_router_alias

            session_id = await asyncio.to_thread(
                resolve_manager_router_alias,
                request,
                _get_user_id(request, auth_provider),
                conversation_store,
                permission_store,
            )
        if isinstance(body, list):
            if not body:
                raise OmnigentError(
                    "session event batch must not be empty",
                    code=ErrorCode.INVALID_INPUT,
                )
            if len(body) > MAX_SESSION_EVENT_BATCH_EVENTS:
                raise OmnigentError(
                    "session event batch exceeds the 100-event limit",
                    code=ErrorCode.INVALID_INPUT,
                )
        await require_session_events(
            request, session_id, body if isinstance(body, list) else [body]
        )
        with contextlib.ExitStack() as in_flight:
            if isinstance(body, list):
                # A sub-agent transcript arrives as one array of up to 100 items with a
                # 10 s client timeout, and persisting it per entry on a store with
                # per-append overhead outlasts that. Each run of batchable entries is
                # authorized once and appended in one store call; every other entry
                # keeps the per-entry path, in order.
                acks: list[dict[str, bool | str]] = []
                for batchable, run in itertools.groupby(body, key=_is_batchable_external_item):
                    if not batchable:
                        delta_authorization = None
                        for event in run:
                            delta_authorization = await _delta_run_authorization(
                                request, session_id, event, delta_authorization
                            )
                            acks.append(
                                await _post_event_impl(
                                    request,
                                    session_id,
                                    event,
                                    in_flight=in_flight
                                    if event.type in _IN_FLIGHT_EVENT_TYPES
                                    else None,
                                    scope_checked=True,
                                    delta_authorization=delta_authorization,
                                    http_status=http_status,
                                )
                            )
                        continue
                    _, run_conv = await _authorized_conversation(
                        request, session_id, external_transcript=True
                    )
                    add_audit_attrs(event_type=_EXTERNAL_CONVERSATION_ITEM_TYPE)
                    events = list(run)
                    item_ids = await _persist_external_conversation_items(
                        session_id,
                        [
                            await _without_claimed_runtime_origin(request, run_conv, event)
                            for event in events
                        ],
                        conversation_store,
                    )
                    # Each item logs once the run is stored; a run that fails logs none.
                    for event in events:
                        log_activity(
                            "session.input",
                            session_id=session_id,
                            http_status=http_status,
                            request=request,
                            body=event,
                            conversation=run_conv,
                        )
                    acks.extend({"queued": False, "item_id": item_id} for item_id in item_ids)
                return acks
            return await _post_event_impl(
                request,
                session_id,
                body,
                in_flight=in_flight if body.type in _IN_FLIGHT_EVENT_TYPES else None,
                scope_checked=True,
                manager_alias=manager_alias,
                http_status=http_status,
            )

    router.include_router(event_router)

    async def ingest_runner_batch(
        *,
        app: Any,
        headers: Headers,
        owner: str | None,
        runner_id: str,
        batch: EventBatchFrame,
    ) -> EventAckFrame:
        """Apply bounded, authenticated runner events through the HTTP event logic."""
        if len(batch.events) > 32 or len(encode_frame(batch).encode("utf-8")) > 256 * 1024:
            return EventAckFrame(batch.id, 0, "event batch exceeds count or size limit")
        request = _RunnerEventContext(app, headers, owner, runner_id)
        delta_authorization = None
        for index, payload in enumerate(batch.events):
            event_type = payload.get("type")
            if event_type not in _RUNNER_EVENT_TYPES:
                return EventAckFrame(batch.id, index, "event type is not allowed on runner tunnel")
            if event_type == _EXTERNAL_CONVERSATION_ITEM_TYPE:
                data = payload.get("data")
                if not isinstance(data, dict) or not isinstance(data.get("source_id"), str):
                    return EventAckFrame(batch.id, index, "source_id required for tunnel replay")
            try:
                body = SessionEventInput.model_validate(payload)
                delta_authorization = await _delta_run_authorization(
                    request, batch.session_id, body, delta_authorization
                )
                await _post_event_impl(
                    request, batch.session_id, body, delta_authorization=delta_authorization
                )
            except _RunnerNotBoundError:
                # The session moved to another runner, which mirrors its own
                # transcript. Acknowledge this runner's late events as handled:
                # older runners turn any rejection into a session failure.
                _logger.info(
                    "Discarding events for session %s from runner %s it was moved off",
                    batch.session_id,
                    runner_id,
                    extra=debug_event(
                        "runner_event_batch_superseded",
                        session_id=batch.session_id,
                        runner_id=runner_id,
                        batch_id=batch.id,
                        batch_size=len(batch.events),
                        event_type=event_type,
                    ),
                )
                return EventAckFrame(batch.id, len(batch.events))
            except OmnigentError as exc:
                return EventAckFrame(
                    batch.id,
                    index,
                    exc.code,
                    retryable=exc.http_status in {408, 429} or exc.http_status >= 500,
                )
            except ValueError:
                return EventAckFrame(batch.id, index, "invalid session event")
            except Exception as exc:
                _logger.exception(
                    "Runner event ingestion failed for session %s",
                    batch.session_id,
                    extra=debug_event(
                        "runner_event_ingest_failed",
                        session_id=batch.session_id,
                        runner_id=runner_id,
                        batch_id=batch.id,
                        batch_size=len(batch.events),
                        applied_count=index,
                        event_type=event_type,
                        failure_stage="apply",
                        error_type=type(exc).__name__,
                        retryable=True,
                    ),
                )
                return EventAckFrame(batch.id, index, "ingest failed", retryable=True)
        return EventAckFrame(batch.id, len(batch.events))

    if register_runner_ingest is not None:
        register_runner_ingest(ingest_runner_batch)

    pull_request_store = server_prs.open_store(conversation_store)

    async def _end_run_pull_request_turn(
        app: Any, session_id: str, labels: Mapping[str, str]
    ) -> None:
        """End the run's PR attribution because a person wrote to the session.

        Also for a session the automation created, whose run label stays for its
        journal. A prompt still being dispatched keeps its run unless that run
        finished or its pending stamp went stale, as when clearing the label.
        """
        run_id = labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
        if not run_id or pull_request_store is None:
            return
        run_finished = False
        if SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id in labels:
            scheduled_store = getattr(getattr(app, "state", None), "scheduled_task_store", None)
            run = (
                await asyncio.to_thread(scheduled_store.get_run, run_id)
                if scheduled_store is not None
                else None
            )
            run_finished = run is not None and run.status not in {
                "scheduled",
                "starting",
                "running",
            }
        try:
            await asyncio.to_thread(
                pull_request_store.end_run_turn, session_id, run_id, run_finished=run_finished
            )
        except Exception:  # PR attribution must not block the message.
            _logger.warning(
                "Could not end a run's pull request attribution",
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _editable_side_chat_sources(user_id: str | None, conv: Conversation) -> list[str]:
        """Return the sessions a side chat was forked from, nearest first.

        Stops at the first source the reporter cannot edit, since a side chat
        needs only read access to its source.
        """
        sources: list[str] = []
        visited = {conv.id}
        current = conv
        while len(sources) < _MAX_SIDE_CHAT_SOURCE_DEPTH:
            labels = current.labels or {}
            source_id = labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
            if labels.get(SIDE_CHAT_LABEL_KEY) != "1" or not source_id or source_id in visited:
                break
            visited.add(source_id)
            try:
                access = await _require_access_and_level(
                    user_id, source_id, LEVEL_EDIT, permission_store, conversation_store
                )
            except OmnigentError:
                break
            source = access.conversation or await asyncio.to_thread(
                conversation_store.get_conversation, source_id
            )
            if source is None:
                break
            sources.append(source_id)
            current = source
        return sources

    async def _store_reported_pull_requests(
        request: Any,
        session_id: str,
        conv: Conversation,
        user_id: str | None,
        body: SessionEventInput,
    ) -> None:
        """Merge the PRs a runner discovered; the runner retries until this succeeds.

        A side chat's PRs are also linked to the sessions it was forked from.
        """
        if pull_request_store is None:
            return
        reports = server_prs.parse_reports(body.data.get("prs"))
        if not reports:
            return
        targets = [session_id, *await _editable_side_chat_sources(user_id, conv)]
        for target_id in targets:
            await require_session_scope(request, target_id)
        for target_id in targets:
            try:
                await asyncio.to_thread(pull_request_store.apply_report, target_id, reports)
            except UnreadablePullRequestsError:  # Retrying cannot help.
                _logger.warning(
                    "Ignoring reported pull requests for an unreadable document",
                    exc_info=True,
                    extra={"session_id": target_id},
                )

    async def _interrupt_running_descendants(
        request: Request | _RunnerEventContext | StartupInputContext, session_id: str
    ) -> None:
        """Interrupt the running sub-agents of an interrupted session, best-effort.

        Parents are interrupted before their own sub-agents, so each is fenced off
        from wakes before its sub-agents' cancelled results report to it. Only the
        sub-agents this replica observes running are reached, from memory.
        """

        async def _interrupt(descendant_id: str) -> None:
            try:
                await _post_event_impl(
                    request,
                    descendant_id,
                    SessionEventInput(type=_INTERRUPT_TYPE, data={}),
                    cascade_subagents=False,
                )
            except Exception:
                _logger.warning(
                    "Couldn't interrupt sub-agent %s of interrupted session %s",
                    descendant_id,
                    session_id,
                    exc_info=True,
                )

        seen = {session_id}
        frontier = [session_id]
        remaining = _MAX_CASCADED_INTERRUPTS
        while frontier:
            level: list[str] = []
            for parent_id in frontier:
                # One past the bound shows whether a running sub-agent is left out.
                child_ids = await asyncio.to_thread(
                    active_sub_agent_ids, parent_id, limit=remaining - len(level) + 1
                )
                for child_id in child_ids:
                    if child_id not in seen:
                        seen.add(child_id)
                        level.append(child_id)
                if len(level) > remaining:
                    break
            truncated = len(level) > remaining
            if truncated:
                _logger.warning(
                    "Interrupted session %s stops only its first %d running sub-agents",
                    session_id,
                    _MAX_CASCADED_INTERRUPTS,
                )
                del level[remaining:]
            for start in range(0, len(level), _CASCADED_INTERRUPT_CONCURRENCY):
                chunk = level[start : start + _CASCADED_INTERRUPT_CONCURRENCY]
                await asyncio.gather(*(_interrupt(descendant_id) for descendant_id in chunk))
            remaining -= len(level)
            frontier = [] if truncated else level

    async def _post_event_impl(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        body: SessionEventInput,
        *,
        http_status: int | None = None,
        **options: Any,
    ) -> dict[str, bool | str]:
        """Submit a session event as :func:`_submit_event` does, and log it.

        :param http_status: The status the events route answers with; ``None`` for an
            event the server submits itself or its runner sends.
        """
        with activity_log(
            "session.input",
            session_id=session_id,
            http_status=http_status,
            request=request,
            body=body,
        ) as activity:
            return await _submit_event(request, session_id, body, activity=activity, **options)

    async def _submit_event(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        body: SessionEventInput,
        in_flight: contextlib.ExitStack | None = None,
        *,
        scope_checked: bool = False,
        manager_alias: bool = False,
        delta_authorization: tuple[str | None, Any] | None = None,
        acting_user_id: str | None = None,
        require_confirmed_stop: bool = False,
        interrupt_target: Conversation | None = None,
        before_stop: Callable[[], Awaitable[None]] | None = None,
        cascade_subagents: bool = True,
        activity: ActivityLog,
    ) -> dict[str, bool | str]:
        """
        Submit a session event (input message, tool output,
        approval, or interrupt).

        Dispatches on ``body.type``:

        - ``"interrupt"`` cancels any active task and publishes a
          ``session.interrupted`` event. Bypasses item persistence. A user's
          interrupt also interrupts the session's running sub-agents, whose
          results then no longer wake it.
        - ``"approval"`` resolves an outstanding elicitation
          in-band (see :func:`_dispatch_approval`).
        - ``"external_assistant_message"`` appends and streams an
          assistant message observed outside the Omnigent task runtime,
          without starting or steering a task.
        - ``"external_conversation_item"`` appends and streams a
          completed item observed outside the Omnigent task runtime,
          without starting or steering a task.
        - ``"external_output_text_delta"`` publishes a transient
          ``response.output_text.delta`` event observed outside the
          Omnigent task runtime, without persisting an item or starting /
          steering a task.
        - ``"external_tool_output_delta"`` publishes transient output for
          an in-progress function call without persisting an item.
        - ``"external_output_reasoning_delta"`` publishes a transient
          ``response.reasoning_text.delta`` event (preceded by one
          ``response.reasoning.started`` when ``data.started`` is true)
          observed outside the Omnigent task runtime, without persisting an
          item or starting / steering a task.
        - ``"external_session_interrupted"`` publishes a
          ``session.interrupted`` event observed outside the Omnigent task
          runtime, without persisting an item or starting / steering a
          task.
        - ``"external_elicitation_resolved"`` marks a native
          harness-originated elicitation as resolved elsewhere so
          subscribed clients clear the pending approval card.
        - ``"external_session_status"`` publishes a terminal-observed
          ``session.status`` edge without persisting an item or
          starting/steering a task.
        - ``"external_background_work"`` records whether work outlives the
          ended turn (``data.running`` boolean) for the sidebar only; it
          publishes no status edge.
        - ``"subagent.status"`` with ``data.idle=true`` publishes idle status
          for transcript inactivity without forwarding a completion
          to the runner.
        - ``"external_model_change"`` persists a terminal-observed
          model switch to ``model_override`` and publishes a
          ``session.model`` SSE event so the web picker reflects it.
        - ``"external_model_options"`` records the model catalog a native
          harness's extension reported (its live model registry) into a
          reload-surviving cache and publishes ``session.model_options`` so
          the web picker populates regardless of how the harness authenticated.
        - ``"external_reasoning_effort_change"`` persists a terminal-observed
          thinking-level switch to ``reasoning_effort`` and publishes a
          ``session.reasoning_effort`` SSE event so the web picker reflects it.
        - ``"external_codex_collaboration_mode_change"`` persists the
          Codex app-server collaboration mode kind as an internal session label
          (``omnigent.codex_native.collaboration_mode``).
        - ``"external_codex_approval_mode_change"`` persists Codex
          approval/sandbox ``terminal_launch_args``.
        - ``"stop_session"`` terminates the live session without
          deleting the conversation (owner-only). Forwarded
          harness-agnostically to the runner, which hard-kills the
          external process for harnesses that have one (claude-native
          kills its tmux pane) and 204s otherwise. Stop is non-sticky:
          it writes no persistent marker, so the next message
          auto-relaunches the session on its (still-online) host via
          the normal message-dispatch relaunch path.
        - ``"retry_session"`` reconnects or relaunches the existing runner
          and retries a failed saved startup input, if one is present.
        - ``"run_in_background"`` asks the bound runner to move the
          session's running tasks to the background (claude-native types
          Ctrl+B into its pane); other harnesses answer 204 and get a 400.
        - ``"message"`` on an ``omnigent claude`` terminal session
          is forwarded to the bound runner for tmux injection only;
          the accepted prompt is persisted later when Claude records
          it in the terminal transcript.
        - Any other (item-typed) event is persisted into
          ``conversation_items`` via the legacy create-or-steer path
          (legacy persist path): if an active
          task is present, the item is delivered into its inbox;
          otherwise a new task is created and started. In both
          cases ``session.input.consumed`` fires with the persisted
          item's id.

        :param session_id: Session/conversation identifier.
        :param body: The validated :class:`SessionEventInput`.
        :param in_flight: When given, the session is marked as having a
            dispatch in flight once the caller is authorized, for the rest
            of the request.
        :param cascade_subagents: Whether a user's interrupt also interrupts the
            session's running sub-agents. ``False`` for each sub-agent the
            cascade interrupts, since the cascade already walks every depth.
        :returns: ``{"queued": True, "item_id": "..."}`` for
            item-typed events, where ``item_id`` is the persisted
            conversation item id also emitted by
            ``session.input.consumed``; ``{"queued": False}`` for
            control and internal transient events.
        :raises OmnigentError: 404 if no session exists.
        """
        # A report must not land on a replica that hands the session off before it is written.
        handoffs_at_request = handoff_count(session_id)
        start_fire_stage("owner_authorization", session_id=session_id)
        internal_interrupt = body.type == _INTERRUPT_TYPE and isinstance(
            request, StartupInputContext
        )
        # Rows the access check reads with all their labels, which the watcher check reuses.
        ancestry: dict[str, Conversation | None] | None = None
        if delta_authorization is not None and body.type in _STREAM_DELTA_EVENT_TYPES:
            user_id, conv = delta_authorization
            if isinstance(request, _RunnerEventContext) and conv.runner_id != request.runner_id:
                raise _RunnerNotBoundError(
                    "session is not bound to this runner", code=ErrorCode.FORBIDDEN
                )
        else:
            label_keys: tuple[str, ...] | None = None
            if body.type in _STREAM_DELTA_EVENT_TYPES:
                label_keys = ()
            elif internal_interrupt:
                label_keys = _INTERRUPT_LABEL_KEYS
            if label_keys is None:
                ancestry = {}
            user_id, conv = await _authorized_conversation(
                request,
                session_id,
                external_transcript=body.type
                in (
                    _EXTERNAL_CONVERSATION_ITEM_TYPE,
                    _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
                    _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
                ),
                label_keys=label_keys,
                loaded=interrupt_target,
                acting_user_id=acting_user_id,
                ancestry=ancestry,
            )
        if not scope_checked:
            await require_session_events(request, session_id, [body])
        from omnigent.server.session_journal import require_current_workflow_run

        await require_current_workflow_run(conversation_store, session_id, body.workflow_run_id)
        if body.question_wake is not None:
            from omnigent.server.child_questions import require_child_question_wake

            require_child_question_wake(session_id, body.question_wake)
        # Read once per request, off the loop, and shared by the checks below.
        message_agent = (
            await asyncio.to_thread(agent_store.get, conv.agent_id)
            if body.type == "message" and conv.agent_id is not None
            else None
        )
        # Resolved at most once per request, off the loop, for every check below.
        native_terminal = _NativeTerminalCheck(agent=message_agent)
        native_harness = (
            await asyncio.to_thread(
                _native_pane_harness,
                conv,
                agent_store=agent_store,
                agent_cache=agent_cache,
                agent=message_agent,
            )
            if body.type == "message"
            else None
        )
        opens_codex_side_chat = body.type == "message" and _opens_codex_side_chat(
            native_harness, body
        )
        if (
            body.type == "message"
            and isinstance(request, Request)
            and native_harness == "codex-native"
            and not await asyncio.to_thread(
                _is_session_owner,
                user_id,
                conv,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
            and (
                opens_codex_side_chat
                or await asyncio.to_thread(
                    _legacy_side_chat_attachment,
                    body.data.get("content"),
                    conv.id,
                    file_store,
                    artifact_store,
                )
            )
        ):
            raise OmnigentError(
                "Only the session's owner can start a side chat", code=ErrorCode.FORBIDDEN
            )
        start_fire_stage("input_validation", session_id=session_id)
        peer_message = body.type == "session_message"
        factory_message_actor: str | None = None
        forwarding_source_id: str | None = None
        # The session a peer message comes from; its agent's input reaches this one.
        peer_source: Any = None
        factory_source_session_id: str | None = None
        forwarding_cap: int | None = None
        # A Slack forward whose message is noted once it's saved, so a replay isn't saved again.
        noted_forward: Any = None
        # Set only by the server, on a validated forward or the saved input it delivers.
        connection_delivery = (
            request.factory_connection_delivery
            if isinstance(request, StartupInputContext)
            else None
        )
        # A person writing to the session, not an agent, workflow or runner.
        human_input = (
            isinstance(request, Request)
            and not peer_message
            and body.workflow_run_id is None
            and not request.headers.get(ORCHESTRATION_SOURCE_HEADER)
            and not request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
            and (
                (body.type == "message" and body.data.get("role", "user") == "user")
                or body.type == _SLASH_COMMAND_TYPE
            )
        )
        user_authored = human_input or (
            isinstance(request, StartupInputContext) and request.user_authored
        )
        if (
            (human_input or peer_message)
            and isinstance(request, Request)
            and getattr(getattr(request.app.state, "factory", None), "factory_team", None)
            is not None
        ):
            from omnigent.factory.team import (
                TEAM_EXECUTION_UNAVAILABLE,
                may_be_a_watchers,
                watcher_records_a_team,
            )

            # A team's watcher runs as its team wherever it's filed, so no one prompts it here.
            # A deleted automation's kept session stays its owner's; a team's still can't run.
            if may_be_a_watchers(conv) and await asyncio.to_thread(
                watcher_records_a_team, request.app.state, conv, ancestry, missing_task=False
            ):
                raise OmnigentError(TEAM_EXECUTION_UNAVAILABLE, code=ErrorCode.CONFLICT)
        interactive_run_id = (
            conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
            if human_input and not conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
            else None
        )
        if peer_message:
            if not isinstance(request, Request):
                raise OmnigentError(
                    "Session messages require a runner HTTP request", code=ErrorCode.FORBIDDEN
                )
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
                target_id=session_id,
                manager_alias=manager_alias,
            )
            peer_source = source
            factory_message_actor = getattr(request.state, "factory_message_actor", None)
            if factory_message_actor is not None and not getattr(
                request.state, "factory_message_project_active", False
            ):
                await _require_access_and_level(
                    factory_message_actor,
                    session_id,
                    LEVEL_EDIT,
                    permission_store,
                    conversation_store,
                )
            from omnigent.server.session_orchestration import (
                orchestration_message,
            )

            destination = await asyncio.to_thread(
                peer_message_context,
                request.app.state,
                source,
                session_id,
                message=body.data.get("message"),
                resolved=resolved_forwards(request),
            )
            if destination is not None and destination.duplicate:
                from omnigent.factory.session_messaging import DUPLICATE_FORWARD_ANSWER

                # The sender counts a success as delivered, so it stops resending the replay.
                return dict(DUPLICATE_FORWARD_ANSWER)
            context = destination.context if destination is not None else None
            if destination is not None:
                forwarding_source_id = source.id
                noted_forward = destination if destination.replay is not None else None
                if destination.delivery is not None:
                    connection_delivery = destination.delivery.saved()
            from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL

            same_project = getattr(request.state, "factory_same_project_message", False) or (
                source.project_id is not None and source.project_id == conv.project_id
            )
            if (
                source.project_id is not None
                and source.project_id == conv.project_id
                and getattr(request.state, "factory_message_project_active", False)
            ):
                factory_source_session_id = source.id
            capped_project_relay = same_project and any(
                key in source.labels for key in (TURN_LEVEL_CAP_LABEL, FORWARDED_INPUT_CAP_LABEL)
            )
            if factory_message_actor is not None or context is not None or capped_project_relay:
                from omnigent.server.factory_turn_cap import (
                    cap_not_preserved,
                    effective_level_cap,
                    enabled,
                )

                caps_enabled = enabled(request.app, user_id)
                forwarding_cap = effective_level_cap(source.labels, forwarded=caps_enabled)
                if context is not None and caps_enabled:
                    forwarding_cap = (
                        min(forwarding_cap, LEVEL_EDIT)
                        if forwarding_cap is not None
                        else LEVEL_EDIT
                    )
                if forwarding_cap is not None and not caps_enabled:
                    raise cap_not_preserved()
            if destination is not None and destination.forward is not None:
                from omnigent.factory.session_messaging import forward_occurrence
                from omnigent.planes.api import delivery_keeps_level_cap

                # A rule watcher's forward reaches the Lead only as its receipt's turn, which
                # keeps the forward's cap.
                state = request.app.state
                return await forward_occurrence(
                    state.factory,
                    state.deliver_factory_turn,
                    state.factory_owner_scope,
                    source_id=source.id,
                    forward=destination.forward,
                    message=body.data.get("message"),
                    level_cap=forwarding_cap,
                    cap_kept=delivery_keeps_level_cap(state.turn_delivery),
                )
            body = orchestration_message(source.id, body.data.get("message"), context=context)
        native_shell_authorized = False
        if (
            body.type == "message"
            and shell_command_from_input(body.data.get("content")) is not None
            and native_harness == "codex-native"
        ):
            # Direct native shell bypasses tool policies, like the environment shell route.
            await _require_access_and_level(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
            native_shell_authorized = True
        if body.type == "message" and await native_terminal(conv):
            _logger.info(
                "Native input received before runner initialization",
                extra=debug_event(
                    "native_input_received",
                    session_id=session_id,
                    runner_id=conv.runner_id,
                    turn_id=None,
                    user_id=None,
                    input_received_at_ms=time.time_ns() // 1_000_000,
                    **input_attributes({"input_stable_id": body.data.get("stable_id")}),
                ),
            )
        if body.type in {
            _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
            _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
        } and not _has_bound_runner_authority(request, conv):
            # Owner-authenticated local forwarders also report native settings.
            await _require_access_and_level(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
        created_by = factory_message_actor or _attribution_user(user_id)
        body_created_by = _attribution_user(body.created_by)
        # False when the author's access check already showed they own the tree, so the
        # provenance check needn't read their grant. Only an owner skips it: ownership
        # doesn't change, but a cached non-owner result may predate another replica's write.
        author_foreign: bool | None = None
        owner_checked = (
            auth_provider is not None
            and permission_store is not None
            and body_created_by != RESERVED_USER_LOCAL
        )
        # The actor a runner names is also the REQUEST-phase policy actor. A deferred wake
        # whose actor can no longer edit the session is recorded as a notice and starts no
        # turn, instead of running as the session owner. Checked before the turn is marked
        # in flight. Other runner events keep the runner's user.
        _runner_actor_enforced = deferred_wake_actor_enforced()
        _request_policy_user = user_id
        if body_created_by is not None:
            if not _has_runner_created_by_authority(request, conv):
                raise OmnigentError(
                    "created_by is reserved for runner-originated session events",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                author_access = await _require_access_and_level(
                    body_created_by,
                    session_id,
                    LEVEL_EDIT,
                    permission_store,
                    conversation_store,
                )
            except OmnigentError:
                deferred_wake = (
                    body.type == "message" and body.data.get("origin") == _DEFERRED_WAKE_ORIGIN
                )
                not_run = _runner_actor_enforced and deferred_wake
                # Logged whatever the switch says, never with the actor's identity.
                _logger.warning(
                    "Runner-named actor lacks edit access on session=%s; event %s",
                    session_id,
                    "not run" if not_run else "attributed to the runner user",
                    extra={
                        "session_id": session_id,
                        "event_type": body.type,
                        "runner_actor_without_edit": True,
                        "runner_actor_enforced": _runner_actor_enforced,
                        "deferred_wake": deferred_wake,
                    },
                )
                if not_run:
                    await _persist_deferred_wake_not_run_notice(session_id, conversation_store)
                    return {"queued": False, _DEFERRED_WAKE_NOT_RUN_KEY: True}
            else:
                created_by = body_created_by
                if _runner_actor_enforced:
                    _request_policy_user = body_created_by
                if (
                    owner_checked
                    and conv.root_conversation_id == conv.id
                    and level_satisfies(author_access.user_grant_level, LEVEL_OWNER)
                ):
                    # The grant read was on the root itself.
                    author_foreign = False
        starts_turn = body.type in _TURN_STARTING_EVENT_TYPES or (
            body.type == _COMPACT_TYPE
            and await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            )
            == "claude-sdk"
        )
        # Archiving keeps the session's grants, so only its owner can pick an
        # archived session back up; other collaborators wait for a restore.
        if (
            human_input
            and conv.archived
            and not await asyncio.to_thread(
                _is_session_owner,
                user_id,
                conv,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
        ):
            raise OmnigentError(
                "This session is archived; only its owner can send messages to it.",
                code=ErrorCode.FORBIDDEN,
            )
        # Checked and marked with no await between, so an input and a
        # ``/clear`` moving the session cannot both proceed. Covers saved
        # startup inputs too, which are dispatched without ``in_flight``.
        # Any compact would work on the original chat, so none runs mid-move.
        if (starts_turn or body.type == _COMPACT_TYPE) and _session_is_moving(session_id):
            raise OmnigentError(
                "This chat is moving to a new session; "
                + (
                    "run /compact there."
                    if body.type == _COMPACT_TYPE
                    else "send the message there."
                ),
                code=ErrorCode.CONFLICT,
            )
        if in_flight is not None and starts_turn:
            # Marked only after authorization, so an unauthorized caller
            # cannot flip a session to "running" even transiently.
            in_flight.enter_context(_mark_dispatch_in_flight(session_id))
        if starts_turn:
            await _mark_foreign_mac_chrome_input(
                request,
                conv,
                user_id,
                peer_source=peer_source,
                author=body_created_by,
                author_foreign=author_foreign,
                source_reads=getattr(
                    getattr(request, "state", None), "orchestration_source_reads", None
                )
                if peer_source is not None
                else None,
            )
        if body.type == "message":
            # The runtime origin is server-set provenance, used only where sender
            # context is on: stamped on what a runner posts, refused from anyone else.
            runner_post = _has_runner_created_by_authority(request, conv)
            origin = body.data.get("origin")
            # A saved input replays from the server itself, after this check let it be saved.
            replayed = isinstance(request, StartupInputContext)
            claims = origin == RUNTIME_MESSAGE_ORIGIN and not runner_post and not replayed
            stamps = runner_post and origin is None and body.data.get("role", "user") == "user"
            # The gate is read only for a post that would be stamped or refused.
            if (claims or stamps) and await session_sender_context(request.app, conv):
                if claims:
                    raise OmnigentError(
                        f"origin {RUNTIME_MESSAGE_ORIGIN!r} is reserved for runner-originated "
                        "messages",
                        code=ErrorCode.FORBIDDEN,
                    )
                body = body.model_copy(
                    update={"data": {**body.data, "origin": RUNTIME_MESSAGE_ORIGIN}}
                )
        elif body.type == _EXTERNAL_CONVERSATION_ITEM_TYPE:
            body = await _without_claimed_runtime_origin(request, conv, body)
        # Validate event type at the route boundary. Anything not in
        # ``_ALLOWED_EVENT_TYPES`` is a client mistake — failing here
        # is far better than silently persisting an item the agent
        # loop will only crash on later when ``parse_item_data`` runs
        # against the payload (rule 15 — fail loud).
        if body.type not in _ALLOWED_EVENT_TYPES:
            raise OmnigentError(
                f"Unknown event type: {body.type!r}. "
                f"Allowed types: {sorted(_ALLOWED_EVENT_TYPES)}",
                code=ErrorCode.INVALID_INPUT,
            )
        # Tag the audit envelope end-event with the event kind so a message,
        # interrupt, approval, stop, … are distinguishable in the audit table.
        # Transient per-chunk echoes suppress the row entirely (they are the
        # firehose; the content is already on the SSE-event logger).
        add_audit_attrs(event_type=body.type)
        if body.type in _TRANSIENT_AUDIT_EVENT_TYPES:
            mark_request_audit_suppressed()
        # Refresh identity within the reporting window, including resumed sessions.
        if debug_sink_enabled() and body.type in _METADATA_OBSERVATION_EVENT_TYPES:
            await asyncio.to_thread(
                log_session_metadata,
                conv,
                observation=body.type,
                resolve_harness=lambda: _resolve_harness(
                    conv, agent_store=agent_store, agent_cache=agent_cache
                ),
            )
        activity.conversation = conv
        if (
            body.type == "message"
            and _has_attachment_block(body.data.get("content"))
            and _codex_side_chat_thread_id(conv) is not None
        ):
            # Refuse before persisting, resuming or forwarding: Codex side chats send text only.
            raise OmnigentError(
                "Codex side chats take text only. Remove the attachment and try again.",
                code=ErrorCode.INVALID_INPUT,
            )
        # For item types, validate the data payload shape against
        # the item-type's discriminator class. The control types
        # (interrupt, approval) bypass the item-persist path and have
        # their own payload schemas — they skip this check (interrupt
        # has no payload; approval's MCP-shape payload is validated
        # inside ``_dispatch_approval``).
        if body.type not in (
            _INTERRUPT_TYPE,
            _APPROVAL_TYPE,
            _MCP_ELICITATION_TYPE,
            _COMPACT_TYPE,
            _CLEAR_TYPE,
            _SLASH_COMMAND_TYPE,
            _STOP_SESSION_TYPE,
            _RETRY_SESSION_TYPE,
            _RUN_IN_BACKGROUND_TYPE,
            _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
            _EXTERNAL_CONVERSATION_ITEM_TYPE,
            _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
            _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
            _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
            _EXTERNAL_SESSION_INTERRUPTED_TYPE,
            _EXTERNAL_SESSION_SUPERSEDED_TYPE,
            _EXTERNAL_BTW_SIDECHAT_TYPE,
            _EXTERNAL_BTW_DISMISS_TYPE,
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
        ):
            try:
                parse_item_data(body.type, {"type": body.type, **body.data})
            except (ValueError, TypeError) as exc:
                raise OmnigentError(
                    f"Invalid data payload for event type {body.type!r}: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        # Set when this message sends a file outside the legacy extensions, which
        # the bound runtime must be able to deliver as a file.
        outgoing_needs_delivery_capability = False
        if body.type in ("message", _SLASH_COMMAND_TYPE):
            from omnigent.inner.native_attachments import (
                CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
                DELIVERY_KEY,
                filesystem_attachment_capability,
                inline_filesystem_attachment_name,
                uses_filesystem_delivery,
            )
            from omnigent.runtime.content_resolver import attachment_delivery

            content = body.data.get("content")
            if isinstance(content, list):
                # Only the upload's stored record decides delivery; a client's
                # claim would put inline bytes on disk past the upload checks.
                for block in content:
                    if isinstance(block, dict):
                        block.pop(DELIVERY_KEY, None)
            policy = _filesystem_attachment_policy(request.app.state)
            inline_name = inline_filesystem_attachment_name(
                content,
                lambda name, mime: attachment_delivery(name, mime, policy) == "filesystem",
            )
            if inline_name is not None:
                raise OmnigentError(
                    f"Attachment {inline_name!r} must be uploaded to the session's "
                    "files and referenced by file_id.",
                    code=ErrorCode.INVALID_INPUT,
                )
            # Unsent uploads survive a switch or fork without appearing in history.
            if file_store is not None and isinstance(content, list):
                filesystem_name: str | None = None
                for block in content:
                    file_id = block.get("file_id") if isinstance(block, dict) else None
                    if not isinstance(file_id, str):
                        continue
                    stored = await asyncio.to_thread(file_store.get, file_id)
                    if stored is None or stored.session_id not in (None, session_id):
                        continue
                    if stored.filename is not None and uses_filesystem_delivery(
                        stored.filename, stored.source_metadata
                    ):
                        filesystem_name = filesystem_name or stored.filename
                        if (
                            filesystem_attachment_capability([stored.filename])
                            == CAP_FILESYSTEM_ATTACHMENT_DELIVERY
                        ):
                            outgoing_needs_delivery_capability = True
                if filesystem_name is not None:
                    await _require_filesystem_attachment_harness(conv, filesystem_name)
        # Fail fast on malformed tools at the boundary. The raw dicts
        # (not the parsed objects) are what the runner stores — the
        # parse call is purely a validator.
        if body.tools:
            try:
                parse_client_side_tool_specs(body.tools)
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if body.type == "message" and body.data.get("role", "user") == "user":
            from omnigent.harnesses.claude_native.bridge import is_auth_slash_command

            if is_auth_slash_command(_extract_user_text_from_event(body)) and (
                await asyncio.to_thread(
                    _native_pane_harness,
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                == "claude-native"
            ):
                raise OmnigentError(
                    "Claude Code's /login and /logout commands require its terminal. "
                    "Run omni setup on the host to sign in or out, then retry.",
                    code=ErrorCode.INVALID_INPUT,
                )
        if (
            (
                body.type == _RETRY_SESSION_TYPE
                or (body.type == "message" and body.data.get("role", "user") == "user")
            )
            and _codex_side_chat_thread_id(conv) is not None
            and is_side_chat_child(conv.labels)
        ):
            conv = await _resume_codex_side_chat(
                request=cast("Request", request),
                conv=conv,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
            )
            if body.type == _RETRY_SESSION_TYPE:
                return {"queued": False, "recovered": True, "recovery": "native_side_chat_ready"}
        if body.type == _RETRY_SESSION_TYPE:
            startup = session_inputs(request.app)
            result = await _retry_session_single_flight(
                request=cast("Request", request),
                session_id=session_id,
                conversation=conv,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
            )
            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            if recoverer is not None:
                await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
            if startup is not None:
                retried = await startup.retry(session_id)
                if retried.changed or (
                    retried.waiting
                    and request.app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY)
                ):
                    await startup.deliver_pending(request.app, session_id)
                    return {**result, "queued": True}
            return result
        # Refuse input the session's saved provider can't serve before saving it.
        if (
            body.type == "message" and body.data.get("role", "user") == "user"
        ) or body.type == _SLASH_COMMAND_TYPE:
            from omnigent.server.routes.sandbox_inference import validate_saved_selection

            await validate_saved_selection(cast("Request", request), conv, conv.model_override)

        startup = session_inputs(request.app)
        may_wait_for_startup = (
            not isinstance(request, (StartupInputContext, _RunnerEventContext))
            and startup is not None
            and (
                (body.type == "message" and body.data.get("role") == "user")
                or (body.type == _SLASH_COMMAND_TYPE and body.data.get("kind") == "skill")
            )
        )

        async def refuse_forwarding_unavailable() -> None:
            # Refuse before persisting: older startup drainers cannot revalidate Slack.
            if forwarding_source_id is not None:
                current_source = await asyncio.to_thread(
                    require_orchestration_source,
                    cast(Request, request),
                    user_id,
                    conversation_store,
                    permission_store,
                    target_id=session_id,
                    manager_alias=manager_alias,
                )
                await asyncio.to_thread(
                    peer_message_context,
                    request.app.state,
                    current_source,
                    session_id,
                    input_available=False,
                )
                from omnigent.factory.session_messaging import FORWARDING_UNAVAILABLE

                raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)

        async def unless_forward_unavailable[T](attempt: Awaitable[T]) -> T:
            """Ready the Lead for a forward, refusing the forward if that fails or stalls."""
            try:
                if forwarding_source_id is None:
                    return await attempt
                # Each step gets the setup request's own budget, which the tunnel doesn't enforce.
                async with asyncio.timeout(_RUNNER_SESSION_INIT_TIMEOUT_S):
                    return await attempt
            except WrongReplicaError:
                raise  # The sender re-addresses the replica that holds the host.
            except OmnigentError as error:
                # A conflict here is a runtime that can't restore the Lead's files.
                if error.http_status >= 500 or error.code in (
                    ErrorCode.SESSION_AGENT_MISSING,
                    ErrorCode.CONFLICT,
                ):
                    await refuse_forwarding_unavailable()
                raise
            except Exception:
                await refuse_forwarding_unavailable()
                raise

        async def wait_for_startup(current: Conversation) -> dict[str, Any] | None:
            """Save this input behind *current*'s startup for its launch to deliver, if it has one."""
            if not may_wait_for_startup or startup is None:
                return None
            # A hardened forward may join an already-ready queue. Runner liveness
            # and native initialization are still checked before it is saved.
            if forwarding_cap is not None and current.labels.get("omnigent.startup") == "ready":
                return None
            if not await startup.accepts(
                current, request.app, _client_holds_host_offline_sends(request.headers)
            ):
                return None
            await refuse_forwarding_unavailable()
            if peer_message:
                current_source = await asyncio.to_thread(
                    require_orchestration_source,
                    request,
                    user_id,
                    conversation_store,
                    permission_store,
                    target_id=session_id,
                    manager_alias=manager_alias,
                )
                await asyncio.to_thread(
                    peer_message_context, request.app.state, current_source, session_id
                )
            # Identity is needed for deferred authorization; a saved task stays
            # accepted after later sharing.
            saved = await startup.enqueue(
                session_id,
                body,
                user_id=factory_message_actor if factory_message_actor is not None else user_id,
                headers=request.headers,
                first=False,
                user_authored=user_authored,
                factory_level_cap=forwarding_cap,
                factory_source_session_id=factory_source_session_id,
                factory_connection_delivery=connection_delivery,
            )
            await startup.deliver_pending(request.app, session_id, current)
            return {
                "queued": True,
                "pending_id": pending_inputs.make_pending_id(session_id, saved.id),
            }

        if (held := await wait_for_startup(conv)) is not None:
            return held
        # ── Policy evaluation (path-agnostic) ────────────────
        # Evaluate policies BEFORE persistence/runner forwarding so
        # enforcement fires on both paths. On DENY, persist the
        # event (possibly with modified body) through whichever
        # path is active, then return the deny verdict. On ALLOW,
        # fall through to the normal persist/forward path.
        _policy_body = body  # may be replaced by OUTPUT deny
        _actor = _build_actor(_request_policy_user)
        # A closed sub-agent session (sys_session_close) rejects new user
        # input — the orchestrator must spawn a fresh session to continue.
        if (
            body.type == "message"
            and body.data.get("role") == "user"
            and is_session_closed(conv.labels, conv.title, conversation_id=conv.id)
        ):
            raise OmnigentError(
                "Session is closed. Start a new sub-agent session to continue.",
                code=ErrorCode.CONFLICT,
            )
        if (
            body.type == "message"
            and body.data.get("role") == "user"
            and conv.agent_id is not None
        ):
            try:
                start_fire_stage("input_policy", session_id=session_id)
                _input_verdict = await _evaluate_input_policy(
                    cast("Request", request),
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    agent_store,
                    runner_router,
                    actor=_actor,
                    file_store=file_store,
                    artifact_store=artifact_store,
                    agent=message_agent,
                )
            except Exception as _policy_exc:
                # Policy evaluation crashed (e.g. factory misconfigured).
                # Log and treat as DENY so the session doesn't hang on
                # "working" forever. The full cause is logged for admins;
                # the denial reason returned to (and streamed at) the client
                # names only the exception class, never its message.
                _logger.warning(
                    "Input policy evaluation failed for %s: %s",
                    session_id,
                    _policy_exc,
                    exc_info=True,
                )
                _input_verdict = {
                    "verdict": "deny",
                    "reason": (
                        "Denied by policy (policy evaluation error: "
                        f"{type(_policy_exc).__name__})."
                    ),
                }
            if _input_verdict is not None:
                # DENY or ASK — don't forward to runner. Publish a
                # deny sentinel on the session stream so the
                # client/REPL sees feedback.
                reason = _input_verdict.get("reason", "Denied by policy")
                # Surface the input-policy block on this post_event's audit row
                # so a "my message was blocked" case is queryable with its reason.
                add_audit_attrs(
                    policy_verdict=_input_verdict.get("verdict", "deny"),
                    policy_phase="input",
                    policy_reason=reason,
                )
                _publish_policy_deny(session_id, reason)
                await _persist_policy_deny_sentinel(
                    session_id,
                    conv,
                    reason,
                    conversation_store,
                    agent_store,
                )
                # Terminal ``response.completed`` renders the sentinel; the
                # trailing ``idle`` ends the turn. A request-phase deny/refuse
                # IS a turn boundary — the client optimistically went "working"
                # on send — but the message never reached a harness, so nothing
                # downstream (harness / interrupt / status file) emits the
                # turn-end. This ``idle`` is that signal; clients that settle a
                # turn only on a ``session.status`` edge (the REPL, the headless
                # ``-p`` client) hang without it. No leading ``running``: the
                # turn never dispatched, and a phantom ``running`` would fold a
                # concurrent live bubble mid-stream.
                _publish_input_deny_terminal(session_id, conv, reason)
                _publish_status(session_id, "idle")
                # Return the same shape the client expects from POST
                # /events so postEvent doesn't throw on an unexpected
                # response body. queued=False signals the event was
                # handled synchronously (denied, not queued for a turn).
                activity.attributes.update(
                    outcome="denied", policy_verdict=_input_verdict.get("verdict")
                )
                return {"queued": False, "denied": True, "reason": reason}
            activity.attributes["policy_verdict"] = "allow"
            start_fire_stage("input_validation", session_id=session_id)
        elif body.type == _SLASH_COMMAND_TYPE and conv.agent_id is not None:
            start_fire_stage("input_policy", session_id=session_id)
            _input_verdict = await _evaluate_input_policy(
                cast("Request", request),
                session_id,
                conv,
                _build_skill_slash_command_policy_body(body),
                conversation_store,
                agent_store,
                runner_router,
                file_store=file_store,
                artifact_store=artifact_store,
            )
            if _input_verdict is not None:
                reason = _input_verdict.get("reason", "Denied by policy")
                _publish_policy_deny(session_id, reason)
                await _persist_policy_deny_sentinel(
                    session_id,
                    conv,
                    reason,
                    conversation_store,
                    agent_store,
                )
                # Terminal response.completed + trailing ``idle`` turn-end (see
                # the message branch above for why the idle is required and the
                # leading running is not).
                _publish_input_deny_terminal(session_id, conv, reason)
                _publish_status(session_id, "idle")
                activity.attributes.update(
                    outcome="denied", policy_verdict=_input_verdict.get("verdict")
                )
                return {"queued": False, "denied": True, "reason": reason}
            activity.attributes["policy_verdict"] = "allow"
            start_fire_stage("input_validation", session_id=session_id)
        elif (
            body.type == "message"
            and body.data.get("role") == "assistant"
            and conv.agent_id is not None
        ):
            _output_verdict = await _evaluate_output_policy(
                session_id,
                conv,
                body,
                conversation_store,
                agent_store,
                runner_router,
                actor=_actor,
            )
            if _output_verdict is not None:
                if _output_verdict.get("_denied_body") is not None:
                    _policy_body = _output_verdict["_denied_body"]
                    body = _policy_body
                # For OUTPUT DENY, fall through to persist the
                # denied body (with sentinel text). The verdict
                # is returned after persistence below.
                if _output_verdict["verdict"] == "deny":
                    pass  # fall through with modified body
                else:
                    return _output_verdict
        elif body.type == "function_call" and body.data.get("evaluate_policy"):
            _tool_verdict = await _evaluate_tool_call_policy(
                session_id,
                conv,
                body,
                conversation_store,
                agent_store,
                runner_router,
                actor=_actor,
            )
            if _tool_verdict is not None:
                return _tool_verdict
            # ALLOW — return explicit verdict so the request does
            # not fall through to the persist-and-forward path.
            # Policy evaluation requests are queries, not items to
            # persist or relay to the harness (which rejects
            # ``function_call`` as an unknown inbound event type).
            return {"verdict": "allow"}

        if body.question_wake is not None:
            from omnigent.server.child_questions import require_child_question_wake

            require_child_question_wake(session_id, body.question_wake)

        async def _wake_bound_runner_for_control(
            wake_conv: Any,
        ) -> tuple[Any, httpx.AsyncClient | None]:
            """
            Relaunch a disconnected-but-wakeable runner for a control event.

            A native-terminal /compact must run in the vendor TUI, so when no
            runner is bound we wake it the same way the message-dispatch path
            does (resume a managed sandbox / relaunch the runner on its still-
            online host), wait for the tunnel to connect, then re-run the
            session-init handshake and relay so the forwarded control reaches
            a live harness. Returns the (possibly re-read) conversation row and
            the resolved runner client, or ``(conv, None)`` when the session
            can't be woken (e.g. the host is offline).

            :param wake_conv: The session row (may have a stale binding).
            :returns: ``(conversation, runner_client_or_None)``.
            :raises OmnigentError: ``WRONG_REPLICA`` when the host tunnel is
                absent here but the host is live on another replica.
            """
            _app_state = request.app.state
            _woken_from = None
            if wake_conv.host_id is not None and await _maybe_wake_stale_resumable_managed_sandbox(
                session_id=session_id,
                conv=wake_conv,
                app_state=_app_state,
                conversation_store=conversation_store,
                request=request,
            ):
                _refreshed = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if _refreshed is not None:
                    _woken_from, wake_conv = wake_conv, _refreshed
            # Cleanup's guard still decides from the read the wake started from.
            _launch_read = guarded_launch_read(getattr(_app_state, "factory", None), _woken_from)
            _client = await _get_runner_client(session_id, runner_router)
            if _client is None and wake_conv.host_id is not None:
                _host_reg = getattr(_app_state, "host_registry", None)
                _tunnel_reg = getattr(_app_state, "tunnel_registry", None)
                # Wrong-replica routing miss, checked before we try to launch:
                # the runner tunnel registers on the same replica as its host,
                # so an absent tunnel here while the host is live elsewhere
                # means the key routed to the wrong replica. Signal it (same as
                # the message path) so the client re-addresses with the key it
                # names, rather than getting a false "reconnect" 503 for a session that
                # is actually wakeable on another replica.
                _host_store = getattr(_app_state, "host_store", None)
                if (
                    _host_reg is not None
                    and _host_store is not None
                    and _host_reg.get(wake_conv.host_id) is None
                ):
                    _elsewhere = await asyncio.to_thread(_host_store.get_host, wake_conv.host_id)
                    if _elsewhere is not None and host_is_live(_elsewhere):
                        raise WrongReplicaError(
                            "session runner is on another replica", host_id=wake_conv.host_id
                        )
                _relaunched_runner_id: str | None = None
                _host_conn = _host_reg.get(wake_conv.host_id) if _host_reg is not None else None
                if _host_conn is not None:
                    _attempt = await _launch_runner_on_host(
                        wake_conv,
                        conversation_store,
                        _host_reg,
                        _host_conn,
                        **({"original_launch": _launch_read} if _launch_read else {}),
                    )
                    # A structured refusal (harness not configured / workspace
                    # missing) leaves no runner to compact against — treat as
                    # unwakeable; the caller surfaces the reconnect error.
                    if _attempt.error_code is None:
                        _relaunched_runner_id = _attempt.runner_id
                elif await _maybe_relaunch_managed_sandbox(
                    session_id=session_id,
                    conv=wake_conv,
                    app_state=_app_state,
                    conversation_store=conversation_store,
                    request=request,
                    original_launch=_launch_read,
                ):
                    _refreshed = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    if _refreshed is not None:
                        wake_conv = _refreshed
                    _client = await _get_runner_client(session_id, runner_router)
                if _client is None:
                    _client = await _wait_for_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_reg,
                        runner_id=_relaunched_runner_id,
                        timeout_s=_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
                        runner_exit_reports=runner_exit_reports,
                    )
            if _client is None:
                return wake_conv, None
            _refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if _refreshed is not None:
                wake_conv = _refreshed
            # Bring the terminal + transcript forwarder up before the control
            # is injected, mirroring the message-dispatch relaunch path.
            # suppress_recovery_turn=True: unlike the message path (which
            # suppresses because the server already persisted a pending message
            # the runner's history load would otherwise start a recovery turn
            # for), /compact persists nothing — so there is no pending item to
            # trigger recovery. Suppression is a harmless no-op here; kept for
            # parity so a wake never spuriously starts a turn.
            await _ensure_runner_session_initialized(
                session_id,
                wake_conv,
                _client,
                conversation_store,
                initializer=getattr(_app_state, "runner_session_initializer", None),
                suppress_recovery_turn=True,
                trigger="native_control",
            )
            await _ensure_runner_relay_ready(
                session_id,
                wake_conv.runner_id,
                _client,
                conversation_store,
                conversation=wake_conv,
            )
            return wake_conv, _client

        if body.type == _STOP_SESSION_TYPE:
            await _require_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
            if before_stop is not None:
                await before_stop()
            if require_confirmed_stop:
                # Refuse a misrouted role Stop before cancelling inputs, even with no runner bound.
                await _raise_if_runner_on_another_replica(
                    conv, request.app.state, conversation_store
                )
        codex_child = conv.kind == "sub_agent" and _is_codex_native_subagent(conv)
        runner_client = None
        resolved_early = False
        if body.type in (_INTERRUPT_TYPE, _STOP_SESSION_TYPE):
            if internal_interrupt and not codex_child:
                # Use the loaded target now and read it fresh after cancelling inputs.
                runner_client = await _get_runner_client(
                    session_id,
                    runner_router,
                    conversation=conv,
                    for_control=True,
                    label_keys=ROUTING_LABEL_KEYS,
                    ancestry=request.ancestry if isinstance(request, InterruptContext) else None,
                    raise_wrong_replica=True,
                )
                if runner_client is None:
                    raise OmnigentError("Runner unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
            elif body.type == _INTERRUPT_TYPE and not codex_child:
                runner_client = await _get_runner_client(
                    session_id,
                    runner_router,
                    conversation=conv,
                    for_control=True,
                    raise_wrong_replica=True,
                )
                resolved_early = True
            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            if recoverer is not None:
                await asyncio.to_thread(recoverer.stop_recovery, conv)
            startup = session_inputs(request.app)
            if startup is not None:
                await startup.cancel(session_id)
        stop_codex_side_chat = (
            body.type == _STOP_SESSION_TYPE
            and _is_codex_native_subagent(conv)
            and is_side_chat_child(conv.labels)
        )
        if stop_codex_side_chat and is_session_closed(
            conv.labels, conv.title, conversation_id=conv.id
        ):
            activity.attributes["outcome"] = "accepted"
            return {"queued": False}
        if body.type == _INTERRUPT_TYPE or stop_codex_side_chat:
            target_session_id = session_id
            interrupt_payload: dict[str, Any] = {"type": "interrupt"}
            response_id = None
            queued_pending_ids: list[str] = []
            # The turn this Stop targets, named on ``session.interrupted`` so a
            # client can tell a late ack for it from a newer turn's events.
            stopped_turn_id: str | None = None
            if codex_child:
                # Native child boundaries come from the Codex forwarder.
                child_thread_id = (conv.labels or {}).get(
                    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
                )
                response_id = body.data.get("response_id") or _session_active_response_cache.get(
                    session_id
                )
                if response_id is None:
                    status = _session_status_cache.get(session_id, conv.live_status)
                    if status in ("running", "waiting"):
                        raise OmnigentError(
                            "The side chat's active turn is not available yet. Try interrupting again.",
                            code=ErrorCode.CONFLICT,
                        )
                    if stop_codex_side_chat:
                        await asyncio.to_thread(
                            conversation_store.set_labels,
                            session_id,
                            {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                        )
                    activity.attributes["outcome"] = "accepted"
                    return {"queued": False}
                if (
                    not isinstance(response_id, str)
                    or not response_id.startswith("codex_")
                    or response_id in ("codex_", "codex_native")
                    or not conv.parent_conversation_id
                    or not child_thread_id
                ):
                    raise OmnigentError(
                        "Cannot identify the Codex side-chat turn to interrupt.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                target_session_id = conv.parent_conversation_id
                interrupt_payload.update(
                    codex_side_thread_id=child_thread_id,
                    codex_side_turn_id=response_id.removeprefix("codex_"),
                )
            else:
                if not internal_interrupt:
                    interrupt_payload["fence_subagent_wakes"] = True
                # Fence the cancelled turn (see _interrupt_fenced_sessions).
                _interrupt_fence_runners.pop(session_id, None)
                _interrupt_fenced_sessions.add(session_id)
                # Read before the forward so a message sent after Stop stays live;
                # marked only if the interrupt lands, else the turn may still run them.
                queued_pending_ids = pending_inputs.pending_ids(session_id)
                # Captured before the forward: by the time the runner answers, a
                # newer turn may own the session's active response id.
                stopped_turn_id = _session_active_response_cache.get(session_id)
            forward_completed = False
            try:
                if internal_interrupt:
                    runner_client = await _get_runner_client(
                        target_session_id,
                        runner_router,
                        for_control=True,
                        label_keys=ROUTING_LABEL_KEYS,
                        raise_wrong_replica=True,
                    )
                elif not resolved_early:
                    runner_client = await _get_runner_client(
                        target_session_id, runner_router, for_control=True
                    )
                interrupt_delivered = False
                interrupt_refused = False
                if runner_client is not None:
                    try:
                        interrupt_resp = await runner_client.post(
                            f"/v1/sessions/{target_session_id}/events",
                            json=interrupt_payload,
                            timeout=5.0,
                        )
                        interrupt_delivered = interrupt_resp.status_code < 400
                        interrupt_refused = not interrupt_delivered
                    except (httpx.HTTPError, ConnectionError):
                        # WSTunnelTransport raises bare ConnectionError on tunnel close.
                        _logger.exception(
                            "Interrupt forward failed for %r",
                            session_id,
                        )
                forward_completed = True
            finally:
                # A different turn active now owns the session's events: a Stop for
                # the captured turn is stale for it. Compared by id only, so pane
                # idle/running pairs for the same turn never suppress a real stop.
                superseded = (
                    not codex_child
                    and stopped_turn_id is not None
                    and (current_turn_id := _session_active_response_cache.get(session_id))
                    is not None
                    and current_turn_id != stopped_turn_id
                )
                if not forward_completed and not codex_child and not superseded:
                    _lift_interrupt_fence(session_id)
            if not interrupt_delivered:
                if codex_child:
                    raise OmnigentError(
                        "Couldn't interrupt the side chat. Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                # The turn keeps running and nothing else lifts the fence —
                # remove it so the turn's remaining output isn't dropped. A
                # superseded stop's fence was already lifted by the newer turn's
                # running edge, so anything set now belongs to a later Stop.
                if not superseded:
                    _lift_interrupt_fence(session_id)
                if interrupt_refused or require_confirmed_stop:
                    # Refused delivery, or a caller requiring confirmation, must
                    # report failure instead of publishing an "Interrupted".
                    raise OmnigentError(
                        "Couldn't stop this turn. Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                # No runner, or one that cannot be reached, may be gone for
                # good; still publish so a stuck UI can clear. Omitted when a
                # newer turn is active, since the session-wide event would
                # finalize that turn's display.
                if not superseded:
                    _publish_interrupted(session_id, response_id=stopped_turn_id)
            elif not codex_child and not superseded:
                # Fence left as is: it was set for this Stop and nothing has lifted it.
                _publish_interrupted(session_id, response_id=stopped_turn_id)
                pending_inputs.mark_interrupted(session_id, queued_pending_ids)
                if cascade_subagents and not internal_interrupt and interrupt_sub_agents_enabled():
                    cascade = asyncio.create_task(
                        _interrupt_running_descendants(request, session_id)
                    )
                    _cascaded_interrupt_tasks.add(cascade)
                    cascade.add_done_callback(_cascaded_interrupt_tasks.discard)
                    # A slow or cancelled Stop request leaves the cascade running.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            asyncio.shield(cascade), timeout=_CASCADED_INTERRUPT_WAIT_S
                        )
            if stop_codex_side_chat:
                await asyncio.to_thread(
                    conversation_store.set_labels,
                    session_id,
                    {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                )
            activity.attributes["outcome"] = "accepted"
            return {"queued": False}
        if body.type == _STOP_SESSION_TYPE:
            control_runner = await _get_runner_client(
                session_id, runner_router, conversation=conv, for_control=True
            )
            if require_confirmed_stop and control_runner is None:
                current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if current is not None and (current.host_id, current.runner_id) != (
                    conv.host_id,
                    conv.runner_id,
                ):
                    raise OmnigentError(
                        "The session's runner changed while stopping; no replacement was created.",
                        code=ErrorCode.CONFLICT,
                    )
            # Shared-session control follows the runner's tunnel. Its host can
            # reconnect elsewhere; only the owner needs host-directed termination.
            if control_runner is None or await _owns_host_runner(conv, conversation_store):
                await _raise_if_runner_on_another_replica(
                    conv, request.app.state, conversation_store
                )
            # Fence the cancelled turn, same as interrupt.
            if require_confirmed_stop and conv.runner_id:
                _interrupt_fence_runners[session_id] = conv.runner_id
            else:
                _interrupt_fence_runners.pop(session_id, None)
            _interrupt_fenced_sessions.add(session_id)
            # Harness-agnostic forward: the runner kills the external
            # process for harnesses that have one (claude-native
            # hard-kills its tmux pane) and 204s otherwise. Unlike the
            # best-effort effort/model_change relay, a failed stop means
            # the session is still alive — so this helper RAISES on a
            # non-2xx / unreachable runner (503) rather than swallowing
            # it, letting the web UI show the stop didn't land instead
            # of closing the dialog as if it succeeded.
            try:
                if require_confirmed_stop:
                    stop_delivered = await _stop_session_via_runner(
                        session_id, runner_router, conversation=conv
                    )
                else:
                    stop_delivered = await _stop_session_via_runner(session_id, runner_router)
            except Exception:
                # Stop didn't land: the turn keeps running, so lift the
                # fence or its remaining output is dropped forever.
                _lift_interrupt_fence(session_id)
                raise
            if not stop_delivered:
                # No runner resolved: nothing else lifts the fence (same as interrupt).
                _lift_interrupt_fence(session_id)
            stop_confirmed = stop_delivered
            stop_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if (
                require_confirmed_stop
                and stop_conv is not None
                and stop_conv.runner_id not in (None, conv.runner_id)
            ):
                # The replacement runner's turn isn't the one stopped: lift the fence for it.
                _lift_interrupt_fence(session_id)
                raise OmnigentError(
                    "The session's runner changed while stopping; no replacement was created.",
                    code=ErrorCode.CONFLICT,
                )
            owns_runner = stop_conv is not None and await _owns_host_runner(
                stop_conv, conversation_store
            )
            if (
                stop_delivered
                and not owns_runner
                and (
                    (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY)
                    or (
                        conv.parent_conversation_id is not None
                        and await asyncio.to_thread(routing_host_id, conv, conversation_store)
                        is not None
                    )
                )
            ):
                # A shared-runner chat owns its harness resources, while the
                # parent owns the runner. Keep the persisted transcript.
                try:
                    cleanup_client = await _get_runner_client(
                        session_id, runner_router, for_control=True
                    )
                    if cleanup_client is None:
                        raise ConnectionError("Shared session runner is unavailable")
                    cleanup_resp = await cleanup_client.delete(
                        f"/v1/sessions/{session_id}", timeout=60.0
                    )
                    cleanup_resp.raise_for_status()
                except (httpx.HTTPError, ConnectionError) as exc:
                    raise OmnigentError(
                        "Couldn't release the session's resources. Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    ) from exc
            # Only the runner's owner stops it: the process serves every chat
            # bound to it, so a sub-agent riding an ancestor's runner leaves it up.
            if stop_conv is not None and stop_conv.host_id and stop_conv.runner_id and owns_runner:
                stop_host_registry = getattr(request.app.state, "host_registry", None)
                host_stopped = await _stop_host_runner_intentionally(
                    session_id,
                    stop_conv.host_id,
                    stop_conv.runner_id,
                    stop_host_registry,
                    conversation_store,
                    host_session_recoverer=getattr(
                        request.app.state, "host_session_recoverer", None
                    ),
                )
                stop_confirmed = stop_delivered or host_stopped
                if not host_stopped:
                    host_conn = (
                        stop_host_registry.get(stop_conv.host_id)
                        if stop_host_registry is not None
                        else None
                    )
                    runner_status = (
                        await _query_host_runner_status(
                            host_conn, stop_host_registry, stop_conv.runner_id
                        )
                        if host_conn is not None and stop_host_registry is not None
                        else None
                    )
                    if runner_status not in {"dead", "unknown"}:
                        raise OmnigentError(
                            "Couldn't confirm the session's runner stopped. Please try again.",
                            code=ErrorCode.RUNNER_UNAVAILABLE,
                        )
                    stop_confirmed = stop_delivered or runner_status == "dead"
            if require_confirmed_stop and conv.runner_id is not None and not stop_confirmed:
                raise OmnigentError(
                    "Couldn't confirm the session's runner stopped; no replacement was created.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if not stop_delivered:
                # False-success backstop. The stop reached NO live runner
                # (``_stop_session_via_runner`` returned False, so there was
                # no tunnel to deliver to). That path treats "no runner bound"
                # as a no-op success — correct for an already-idle session,
                # but WRONG for an orphaned one whose persisted status is
                # still running/waiting: the runner died (a server replica
                # outlived it, a crashed host, a graceful disconnect
                # mid-turn), so nothing is left to emit the terminal edge, and
                # returning 2xx below would report a stop that never actually
                # settled the session. Reconcile that exact case to idle so
                # the success we return is honest. (A host-spawned session
                # whose runner is still live hits ``stop_delivered=True``
                # above and its tunnel-drop disconnect handler publishes the
                # terminal edge, so it never reaches here.)
                #
                # Only fire when the runner is confirmed gone from every
                # replica: no live tunnel here (that's WHY the stop couldn't
                # be delivered) AND ``runner_last_seen`` stale past the TTL,
                # so a runner merely mid-reconnect — or alive on another
                # replica — inside the grace window is left untouched.
                stop_connectivity = await asyncio.to_thread(
                    conversation_store.get_session_connectivity, [session_id]
                )
                stop_conn = stop_connectivity.get(session_id)
                # A child cannot stop the shared host process as fallback.
                # A live shared runner must acknowledge its session cleanup.
                if (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and runner_seen_is_fresh(stop_conn.runner_last_seen)
                    and not owns_runner
                    and (
                        conv.parent_conversation_id is not None
                        or (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY)
                    )
                    and await asyncio.to_thread(routing_host_id, conv, conversation_store)
                    is not None
                ):
                    raise OmnigentError(
                        "Couldn't reach the shared session's runner to confirm it stopped. "
                        "Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and not runner_seen_is_fresh(stop_conn.runner_last_seen)
                    and _session_status_from_cache(
                        session_id,
                        stop_conv.live_status if stop_conv is not None else None,
                    )
                    == "running"
                ):
                    await asyncio.to_thread(
                        reconcile_orphaned_running_status,
                        session_id,
                        conversation_store,
                        int(time.time()) - RUNNER_LIVENESS_TTL_S,
                        host_session_recoverer=getattr(
                            request.app.state, "host_session_recoverer", None
                        ),
                    )
            if stop_conv is not None and (stop_conv.labels or {}).get(
                RUN_INTERRUPTED_AT_LABEL_KEY
            ):
                # The user ended the run (failed stops raised above), so the Inbox
                # stops offering to resume it.
                await asyncio.to_thread(
                    conversation_store.set_labels, session_id, {RUN_INTERRUPTED_AT_LABEL_KEY: ""}
                )
            # Stop is non-sticky: no persistent marker is written. The
            # runner tunnel dropping above flips ``runner_online`` to false
            # honestly, and the next message auto-relaunches the session on
            # its (still-online) host via the normal message-dispatch
            # relaunch path below.
            try:
                _srv_id = _get_installation_id()
                _anon = _tel_anon_user_id(user_id, _srv_id)
                _tel_emit(
                    _TelSessionStoppedEvent(
                        session_id=session_id,
                        installation_id=_srv_id,
                        anon_user_id=_anon,
                    )
                )
            except Exception:
                pass
            activity.attributes["outcome"] = "accepted"
            return {"queued": False}
        if body.type == _APPROVAL_TYPE:
            # Deliver the verdict through the shared resolver: it
            # sets any server-side harness Future (owner-checked),
            # clears the sidebar badge, and forwards
            # to the runner for runner-side (policy) elicitations.
            # The dedicated URL endpoint (``.../elicitations/{eid}/
            # resolve``) routes through the same helper.
            resolution = await _resolve_elicitation(
                session_id,
                body.data,
                runner_router,
                conversation_store,
                resolved_by=created_by,
            )
            if resolution == "in_flight":
                return {"queued": False, "already_answered": True}
            if resolution in ("stale", "expired"):
                return {"queued": False}
            await settle_pending_count_writes()
            # Apply any policy writes deferred by the relay tool-call ASK gate
            # (e.g. a cost-budget checkpoint) now that the verdict is in.
            await _apply_pending_policy_ask_writes(
                session_id, conv, conversation_store, agent_store, body.data
            )
            activity.attributes["outcome"] = "accepted"
            return {"queued": False}
        if body.type == _MCP_ELICITATION_TYPE:
            # The runner's inline MCP elicitation callback fires when
            # an external MCP server sends ``elicitation/create``
            # during a ``tools/call``. Publish the elicitation as an
            # SSE event (approval card in web UI, y/a/n prompt in
            # REPL) and return the elicitation_id immediately so the
            # runner can park on ``pending_approvals``. The user's
            # verdict arrives later via ``type: "approval"`` →
            # ``_resolve_elicitation`` → ``_forward_approval_to_runner``
            # → runner's ``pending_approvals`` resolves.
            elicit_data = body.data or {}
            elicit_id = f"elicit_{secrets.token_hex(16)}"
            elicit_params = ElicitationRequestParams(
                mode="form",
                message=elicit_data.get("message", ""),
                requestedSchema=elicit_data.get("requestedSchema"),
            )
            event = ElicitationRequestEvent(
                type="response.elicitation_request",
                elicitation_id=elicit_id,
                params=elicit_params,
            )
            _mcp_elicit_payload = event.model_dump()
            from omnigent.server.routes import sessions as _sessions_facade

            _sessions_facade.session_stream.publish(session_id, _mcp_elicit_payload)
            # Mirror the prompt into ancestor streams so a sub-agent MCP
            # elicitation surfaces in the parent (polly) chat with a
            # ``target_session_id`` pointing back at this child. The
            # verdict still arrives via the generic ``approval`` event,
            # which mirrors the resolved signal back up through
            # ``_resolve_elicitation``.
            await asyncio.to_thread(
                _publish_elicitation_request_to_ancestors,
                conversation_store,
                session_id,
                _mcp_elicit_payload,
            )
            return {"queued": False, "elicitation_id": elicit_id}
        if body.type == _COMPACT_TYPE:
            # Unified control dispatch (designs/CLAUDE_NATIVE.md
            # "Control events dispatch on the runner"): forward /compact
            # to the bound runner first, regardless of harness. The
            # runner dispatches by harness — native harnesses inject
            # /compact into the vendor TUI and return 200 on success or
            # 5xx on failure. SDK harnesses return 204 (no-op) because
            # their context is controlled entirely by the vendor harness.
            # A 4xx/5xx from the runner is surfaced as an error.
            # TUI budget, not the 5s default: the claude-native handler
            # drives a delivery-verified slash-command inject, and a timeout
            # here would surface as an error mid-TUI-compact.
            runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": _COMPACT_TYPE},
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            if runner_result is not None and runner_result.status_code == 200:
                return {"queued": False}
            if runner_result is not None and runner_result.status_code != 204:
                raise OmnigentError(
                    f"Compaction failed: runner returned {runner_result.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            # ``runner_result is None`` means no runner was reachable. For a
            # native-terminal session /compact MUST run in the vendor TUI —
            # falling through to server-side in-process compaction is wrong
            # (it wouldn't compact the terminal's own context) and errors for
            # a harness that declares no LLM model. A disconnected-but-wakeable
            # session (runner_asleep / host_asleep) should wake and compact
            # just like sending a message does, so relaunch the runner the same
            # way the message-dispatch path does, then retry the forward once.
            if runner_result is None and await native_terminal(conv):
                conv, woke_client = await _wake_bound_runner_for_control(conv)
                if woke_client is not None:
                    # Same TUI-inject budget as the initial forward: a
                    # just-relaunched runner is the slow case (cold pane, just
                    # advertised), and the claude-native injector's worst case
                    # (~16s) exceeds the 5s default — a timeout there returns
                    # None and would wrongly fall through to the "reconnect"
                    # 503 while Claude Code is actually compacting.
                    runner_result = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        {"type": _COMPACT_TYPE},
                        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                    )
                    if runner_result is not None and runner_result.status_code == 200:
                        return {"queued": False}
                    if runner_result is not None and runner_result.status_code != 204:
                        raise OmnigentError(
                            f"Compaction failed: runner returned {runner_result.status_code}",
                            code=ErrorCode.INTERNAL_ERROR,
                        )
                # Native session that couldn't be woken (host offline) — the
                # runner is the only thing that can compact it, so surface a
                # clear "reconnect first" error rather than falling through to
                # in-process compaction (which fails with a confusing
                # no-LLM-model message).
                raise OmnigentError(
                    "Can't compact this session while its runner is offline. "
                    "Reconnect the session (send a message to wake it), then "
                    "run /compact again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            raise OmnigentError(
                "/compact is not available for this session type.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.type == _CLEAR_TYPE:
            if (
                clear_session_into_fresh_session is not None
                and isinstance(request, Request)
                and await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
                == "claude-sdk"
            ):
                source = conv

                async def release_source_client() -> None:
                    # The runner drops the old session's live SDK client and
                    # history (an older runner no-ops with 204). The marker keeps
                    # a new runner from releasing for an older server.
                    release = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        {"type": _CLEAR_TYPE, "continue_in_new_session": True},
                        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                    )
                    if release is None and source.runner_id is not None:
                        # Unreachable here may mean live on another replica.
                        await _raise_if_runner_on_another_replica(
                            source, request.app.state, conversation_store
                        )
                        # A still-registered runner that could not be reached
                        # may hold the client or a turn; only an offline one
                        # continues without the release.
                        if runner_router is not None and runner_router.runner_is_online(
                            source.runner_id
                        ):
                            raise OmnigentError(
                                "Couldn't reach this session's runner to run /clear. Try again.",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    if release is not None and release.status_code == 409:
                        raise OmnigentError(
                            "Stop the current turn before running /clear.",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if release is not None and release.status_code not in (200, 204):
                        raise OmnigentError(
                            f"Clear failed: runner returned {release.status_code}",
                            code=ErrorCode.INTERNAL_ERROR,
                        )

                # Eligibility is checked before the client is released; the work
                # then moves to a fresh session on the same placement.
                new_session_id = await clear_session_into_fresh_session(
                    request, conv, release_source_client
                )
                return {"queued": False, "session_id": new_session_id}
            # Like /compact, /clear runs in the vendor TUI: the runner types the
            # harness's own /clear, and the harness rotates the terminal onto a
            # fresh session that viewers follow via ``session.superseded``.
            clear_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": _CLEAR_TYPE},
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            if clear_result is None and await native_terminal(conv):
                conv, woke_client = await _wake_bound_runner_for_control(conv)
                if woke_client is None:
                    raise OmnigentError(
                        "Can't clear this session while its runner is offline. "
                        "Reconnect the session (send a message to wake it), then "
                        "run /clear again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                clear_result = await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {"type": _CLEAR_TYPE},
                    timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                )
            if clear_result is not None and clear_result.status_code == 200:
                return {"queued": False}
            if clear_result is not None and clear_result.status_code != 204:
                raise OmnigentError(
                    f"Clear failed: runner returned {clear_result.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            raise OmnigentError(
                "/clear is not available for this session type.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.type == _RUN_IN_BACKGROUND_TYPE:
            # The runner types the harness's own background key into its pane.
            # A sleeping runner has nothing running, so this never wakes one.
            background_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": _RUN_IN_BACKGROUND_TYPE},
            )
            if background_result is None:
                # Unreachable here may mean live on another replica.
                await _raise_if_runner_on_another_replica(
                    conv, request.app.state, conversation_store
                )
                raise OmnigentError(
                    "Couldn't reach this session's runner to move its task to the background.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if background_result.status_code == 200:
                return {"queued": False}
            if background_result.status_code == 204:
                raise OmnigentError(
                    "Running a task in the background is not available for this session.",
                    code=ErrorCode.INVALID_INPUT,
                )
            raise OmnigentError(
                "Couldn't move the task to the background: "
                f"runner returned {background_result.status_code}",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if body.type == "compaction":
            import uuid as _uuid

            item = NewConversationItem(
                type="compaction",
                response_id=f"compact_{_uuid.uuid4().hex}",
                data=parse_item_data("compaction", body.data),
            )
            await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [item],
            )
            return {"queued": True}
        if body.type == _EXTERNAL_ASSISTANT_MESSAGE_TYPE:
            item_id = await _persist_external_assistant_message(
                session_id,
                body,
                conversation_store,
            )
            return {"queued": False, "item_id": item_id}
        if body.type == _EXTERNAL_CONVERSATION_ITEM_TYPE:
            from omnigent.server.factory_turn_cap import enabled as forwarded_caps_enabled
            from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

            receipt_enabled = forwarded_caps_enabled(request.app, user_id) and bool(
                conv is not None and conv.labels.get(FORWARDED_INPUT_CAP_LABEL)
            )

            async def _input_receipt(input_id: str) -> None:
                from omnigent.server.factory_turn_cap import enabled

                if not enabled(request.app, user_id):
                    return
                source_id = body.data.get("source_id")
                if not isinstance(source_id, str):
                    return
                await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {
                        "type": "factory_input_receipt",
                        "input_stable_id": input_id,
                        "source_id": source_id,
                    },
                )

            async def _direct_input() -> None:
                # Typed in a native terminal; read the label as the item lands.
                current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                labels = current.labels if current is not None else conv.labels if conv else {}
                await _end_run_pull_request_turn(getattr(request, "app", None), session_id, labels)

            item_id = await _persist_external_conversation_item(
                session_id,
                conv,
                body,
                conversation_store,
                created_by=created_by,
                background_title_coordinator=background_title_coordinator,
                enabled=background_session_titles_enabled(request.headers),
                on_direct_input=_direct_input,
                on_input_receipt=_input_receipt if receipt_enabled else None,
                saved_echo_waits=(
                    (flags := getattr(request.app.state, "feature_flags", None)) is not None
                    and flags.enabled(Feature.SAVED_MESSAGE_DELIVERY)
                ),
            )
            return {"queued": False, "item_id": item_id}
        if body.type == _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE:
            _publish_external_output_text_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE:
            _publish_external_tool_output_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE:
            _publish_external_output_reasoning_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_INTERRUPTED_TYPE:
            response_id = body.data.get("response_id")
            if response_id is not None and not isinstance(response_id, str):
                raise OmnigentError(
                    "external_session_interrupted data.response_id must be a string",
                    code=ErrorCode.INVALID_INPUT,
                )
            # The native turn ended interrupted, so input it had taken was cancelled with it.
            pending_inputs.mark_handed_off_interrupted(session_id)
            _publish_interrupted(session_id, response_id=response_id)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_SUPERSEDED_TYPE:
            target_conversation_id = body.data.get("target_conversation_id")
            if not isinstance(target_conversation_id, str) or not target_conversation_id.strip():
                raise OmnigentError(
                    "external_session_superseded requires a non-empty string "
                    "data.target_conversation_id",
                    code=ErrorCode.INVALID_INPUT,
                )
            reason = body.data.get("reason", "clear")
            if reason not in get_args(SupersessionReason):
                raise OmnigentError(
                    "external_session_superseded data.reason must be one of "
                    f"{', '.join(get_args(SupersessionReason))}",
                    code=ErrorCode.INVALID_INPUT,
                )
            # The native move already happened; loop cleanup must not prevent its redirect.
            await _stop_superseded_loops(session_id, conversation_store)
            target = target_conversation_id.strip()
            if reason == "clear":
                _publish_session_superseded(session_id, target)
            else:
                _publish_session_superseded(session_id, target, reason=reason)
            return {"queued": False}
        if body.type == _EXTERNAL_BTW_SIDECHAT_TYPE:
            question = body.data.get("question")
            answer = body.data.get("answer")
            if not isinstance(question, str) or not isinstance(answer, str) or not answer:
                raise OmnigentError(
                    "external_btw_sidechat requires string data.question and a "
                    "non-empty string data.answer",
                    code=ErrorCode.INVALID_INPUT,
                )
            _publish_btw_sidechat(
                session_id,
                question=question,
                answer=answer,
                truncated=bool(body.data.get("truncated")),
            )
            return {"queued": False}
        if body.type == _EXTERNAL_BTW_DISMISS_TYPE:
            # The reader closed the web /btw overlay; forward an Escape to the
            # pane so the terminal's own overlay closes in lockstep. Transient
            # and best-effort: nothing is persisted, and the pane overlay also
            # auto-dismisses on the next injected message, so a runner that is
            # unreachable (or a non-claude-native harness that no-ops) is fine.
            await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": "btw_dismiss"},
            )
            return {"queued": False}
        if body.type == _EXTERNAL_ELICITATION_RESOLVED_TYPE:
            elicitation_id = body.data.get("elicitation_id")
            if not isinstance(elicitation_id, str):
                raise OmnigentError(
                    "external_elicitation_resolved requires string data.elicitation_id.",
                    code=ErrorCode.INVALID_INPUT,
                )
            entry = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
            if entry is not None and entry[1].get("params", {}).get("target_session_id") not in (
                None,
                session_id,
            ):
                raise OmnigentError(
                    "Elicitation does not belong to this session.",
                    code=ErrorCode.INVALID_INPUT,
                )
            _signal_harness_elicitation_resolved_by_id(session_id, elicitation_id)
            if (
                entry is not None and entry[1].get("params", {}).get("native_delivery") is not None
            ) or pending_elicitations.native_resolution_for(
                session_id, elicitation_id
            ) == "unanswered":
                # The attempted web verdict may differ from the terminal's answer.
                _publish_elicitation_resolved(session_id, elicitation_id)
                await asyncio.to_thread(
                    _publish_elicitation_resolved_to_ancestors,
                    conversation_store,
                    session_id,
                    elicitation_id,
                )
            return {"queued": False}
        if body.type in (_EXTERNAL_SESSION_STATUS_TYPE, _SUBAGENT_STATUS_TYPE):
            status_intake = _next_status_intake()
            status_at_intake = _session_status_cache.get(session_id)
            status = body.data.get("status")
            if body.type == _SUBAGENT_STATUS_TYPE:
                if body.data.get("idle") is not True:
                    raise OmnigentError(
                        "subagent.status requires data.idle to be true",
                        code=ErrorCode.INVALID_INPUT,
                    )
            elif not isinstance(status, str) or status not in _EXTERNAL_SESSION_STATUS_VALUES:
                raise OmnigentError(
                    f"external_session_status requires data.status in "
                    f"{sorted(_EXTERNAL_SESSION_STATUS_VALUES)}; got {status!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            failure_intake = (
                failed_status_intake_attributes(
                    body.data,
                    runner_id=conv.runner_id,
                    connection=bound_runner_connection(
                        getattr(request.app.state, "tunnel_registry", None), conv.runner_id
                    ),
                    source="bound_runner_at_intake",
                )
                if status == "failed"
                else None
            )
            response_id = body.data.get("response_id")
            if response_id is not None and not isinstance(response_id, str):
                raise OmnigentError(
                    f"{body.type} data.response_id must be a string",
                    code=ErrorCode.INVALID_INPUT,
                )
            # ``None`` (field absent) = no information; leave the sticky
            # tally untouched (the PTY-activity ``idle`` carries none). An
            # explicit ``0`` from a ``Stop`` hook is authoritative and clears
            # the tally, so a finished background shell drops the indicator.
            raw_bg_count = body.data.get("background_task_count")
            bg_count = (
                raw_bg_count
                if isinstance(raw_bg_count, int)
                and not isinstance(raw_bg_count, bool)
                and raw_bg_count >= 0
                else None
            )
            # Per-shell detail behind that count, so the UI can name each
            # running shell. Best-effort: an older runner sends the count with no
            # detail, and the server keeps it in lockstep with the tally (see
            # ``_publish_status``).
            bg_tasks = _parse_background_tasks(body.data.get("background_tasks"))
            # Why a still-running session is parked, e.g. a permission prompt
            # the web UI does not mirror. Absent or blank = not parked, so the
            # indicator falls back to its ordinary working label.
            raw_blocked_on = body.data.get("blocked_on")
            blocked_on = (
                raw_blocked_on if isinstance(raw_blocked_on, str) and raw_blocked_on else None
            )
            if body.type == _SUBAGENT_STATUS_TYPE:
                # A transcript lull publishes idle but is not a runner completion.
                _publish_status(
                    session_id,
                    "idle",
                    None,
                    status_intake=status_intake,
                    response_id=response_id,
                    background_task_count=bg_count,
                    background_tasks=bg_tasks,
                    blocked_on=blocked_on,
                )
                return {"queued": False}
            assert isinstance(status, str)
            # A background-task ``waiting`` marks an ended turn, so deliver it
            # as ``idle``: the session takes a new message now, and for a
            # sub-agent the terminal-delivery branch below must fire (otherwise
            # the orchestrator hangs). The tally still drives the indicator.
            # The claude-native forwarder no longer sends ``waiting`` at all —
            # this normalizes it for runners that predate that change.
            effective_status = _background_task_delivery_status(status, bg_count, conv)
            if effective_status != status:
                status = effective_status
                body.data["status"] = status
            # Terminal edges carry the harness's own persisted text: the
            # child's result on ``idle``, and on ``failed`` — when the
            # forwarder attached no detail — its error report (claude-native's
            # StopFailure edge posts none). Enriched before the reason is
            # derived so the pill, ``last_task_error``, and the parent inbox
            # all see the same detail.
            data = await _enrich_terminal_status_with_subagent_output(
                body.data, status, session_id, conversation_store
            )
            # Surface the failure reason a native forwarder carries so a
            # top-level session sees it on its own status edge and persisted
            # last_task_error, not only the sub-agent parent-inbox path.
            output = data.get("output")
            status_error: ErrorDetail | None = None
            if status == "failed" and isinstance(output, str) and output.strip():
                harness = await asyncio.to_thread(
                    _resolve_harness,
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                # Native forwarders share the output and reauth fields.
                # Codex-specific codes require a resolved Codex session.
                if harness == "codex-native" and data.get("reauth_required") is True:
                    error_code = "codex_reauth_required"
                elif harness == "codex-native" and body.data.get("output"):
                    error_code = "codex_turn_error"
                else:
                    error_code = "native_turn_error"
                classified_code = classify_native_turn_error(error_code, output)
                # Claude Code's refusal text identifies the cause, so the card can name the fix.
                diagnosis = None
                if classified_code == "client_update_required":
                    diagnosis = diagnose_client_update_required(output)
                elif classified_code == "content_policy_refusal":
                    diagnosis = diagnose_content_policy_refusal(output)
                if harness == "codex-native" and classified_code in {
                    "codex_turn_error",
                    "native_turn_error",
                }:
                    diagnosis = diagnose_codex_model_rejection(output)
                if classified_code == CODEX_PROVIDER_AUTH_FAILED:
                    diagnosis = diagnose_codex_provider_auth_failure(output)
                compaction_model = data.get("compaction_model")
                selected_model = data.get("selected_model")
                if (
                    harness == "codex-native"
                    # A fork doesn't renew an expired login, so keep its sign-in recovery.
                    and classified_code
                    not in {"codex_reauth_required", CODEX_PROVIDER_AUTH_FAILED}
                    and isinstance(compaction_model, str)
                    and compaction_model
                    and isinstance(selected_model, str)
                    and selected_model
                ):
                    diagnosis = diagnose_codex_compaction_model_failure(
                        classified_code,
                        compaction_model=compaction_model,
                        selected_model=selected_model,
                    )
                    # A retry can clear a temporary failure, so keep its retryable code.
                    if classified_code not in {"rate_limit_exceeded", "transient_upstream_error"}:
                        classified_code = CODEX_COMPACTION_MODEL_FAILED
                status_error = ErrorDetail(
                    code=classified_code,
                    message=turn_error_display_message(classified_code, output.strip()),
                    title=diagnosis.title if diagnosis else None,
                    cause=diagnosis.cause if diagnosis else None,
                    remediation=diagnosis.remediation if diagnosis else None,
                )
            # A confirmed turn completion after a failure means a later turn
            # succeeded, so the earlier failure must not outlive it.
            turn_completed = status == "idle" and data.get("turn_completed") is True
            harness: str | None = None
            harness_resolved = False
            reports_turn_end = False
            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            recovery_terminal = turn_completed
            if status == "idle" and (recoverer is not None or session_triggers.enabled()):
                harness = await asyncio.to_thread(
                    _native_pane_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
                harness_resolved = True
                terminal_status = native_subagent_terminal_status(
                    status,
                    harness=harness,
                    turn_outcome=data.get("turn_outcome"),
                    turn_completed=data.get("turn_completed"),
                )
                # The same rule as a sub-agent's return: a Claude idle without its
                # Stop hook is an activity observation, not the end of the turn.
                if session_triggers.enabled():
                    reports_turn_end = terminal_status == "completed"
                if recoverer is not None:
                    recovery_terminal = turn_completed or (
                        is_native_harness(harness) and terminal_status is not None
                    )
            if recoverer is not None and (
                status in {"running", "failed", "waiting"} or recovery_terminal
            ):
                await asyncio.to_thread(
                    recoverer.record_turn,
                    session_id,
                    conv.runner_id,
                    response_id,
                    finished=status in {"failed", "waiting"}
                    or recovery_terminal
                    or bool(blocked_on),
                )
            recovered_from_failure = (
                turn_completed and _session_status_cache.get(session_id) == "failed"
            )
            if status_error is not None:
                failed_agent_name = await asyncio.to_thread(
                    _response_agent_name_from_store, conversation_store, session_id, response_id
                )
                await _persist_session_status_error_labels(
                    session_id,
                    status_error,
                    conversation_store,
                    owner_runner_id=conv.runner_id,
                    agent_name=failed_agent_name,
                )
            elif status == "running" or recovered_from_failure:
                await _persist_session_status_error_labels(session_id, None, conversation_store)
            _publish_status(
                session_id,
                status,
                status_error,
                turn_completed=turn_completed,
                reports_turn_end=reports_turn_end,
                status_intake=status_intake,
                status_at_intake=status_at_intake,
                failure_origin="external_session_status",
                failure_intake=failure_intake,
                failure_context=data.get("failure_context"),
                response_id=response_id,
                background_task_count=bg_count,
                background_tasks=bg_tasks,
                blocked_on=blocked_on,
            )
            # The event's data isn't checked for these, so another type is logged as None.
            sent_outcome = data.get("turn_outcome")
            sent_completed = data.get("turn_completed")
            log_activity(
                "session.status",
                session_id=session_id,
                conversation=conv,
                status=status,
                response_id=response_id,
                turn_outcome=sent_outcome if isinstance(sent_outcome, str) else None,
                turn_completed=sent_completed if isinstance(sent_completed, bool) else None,
                error_code=status_error.code if status_error is not None else None,
                **({"harness": harness} if harness_resolved else {}),
            )
            if (
                conv.parent_conversation_id is not None
                and status in {"idle", "failed"}
                and conv.labels.get("omnigent.wrapper") != "claude-code-native-ui-subagent"
            ):
                if not harness_resolved:
                    harness = await asyncio.to_thread(
                        _native_pane_harness,
                        conv,
                        agent_store=agent_store,
                        agent_cache=agent_cache,
                    )
                outcome = native_subagent_terminal_status(
                    status,
                    harness=harness,
                    turn_outcome=data.get("turn_outcome"),
                    turn_completed=data.get("turn_completed"),
                )
                if outcome is not None:
                    await record_subagent_activity(
                        session_id,
                        "returned",
                        conversation_store,
                        turn_id=response_id,
                        status=outcome,
                    )
            # Emit a turn-end telemetry event for native harnesses. "idle"
            # means the turn completed normally; "failed" means it errored.
            # No latency or token deltas are available on this path.
            if status in {"idle", "failed"}:
                await notify_stored_turn_end(
                    session_id,
                    "completed" if status == "idle" else "failed",
                    conversation_store,
                    owner_id=user_id,
                    before_position=conv.next_position,
                )
                _tel_emit(
                    _TelTurnEndEvent(
                        installation_id=_get_installation_id(),
                        session_id=session_id,
                        anon_user_id=_tel_anon_user_id(user_id, _get_installation_id()),
                        host_installation_id=_tel_parse_installation_id(
                            request.headers.get(_TEL_INSTALLATION_ID_HEADER)
                        ),
                        status="completed" if status == "idle" else "failed",
                        latency_ms=None,
                        model=None,
                        input_tokens=None,
                        output_tokens=None,
                        cost_usd=None,
                    )
                )
            forward_body = body.model_dump(exclude={"workflow_run_id"})
            forward_body["data"] = data
            runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                forward_body,
            )
            if (
                conv.kind == "sub_agent"
                and status in {"idle", "failed"}
                and not _is_codex_native_subagent(conv)
                and not _is_devin_native_subagent(conv)
            ):
                # Codex-internal and devin-native children are mirrors with no
                # runner inbox work entry to forward terminal status to: codex
                # collab threads live in the app-server thread tree, and a
                # devin sub-agent is a reconstructed chain of the parent
                # session, never an omnigent-dispatched runner sub-agent.
                if runner_result is None:
                    # The child's pinned runner_id is stale — its runner was
                    # relaunched under a new id and only the parent was
                    # rebound, so the child points at a dead runner forever and
                    # this terminal status would 503 indefinitely while the
                    # parent hangs waiting for the child's inbox result. Heal
                    # the binding and re-deliver through the parent's live
                    # runner before failing.
                    from omnigent.server.routes import sessions as _sf

                    recovered = await _sf._recover_subagent_status_forward_via_parent(
                        conv,
                        runner_router,
                        getattr(request.app.state, "tunnel_registry", None),
                        conversation_store,
                        forward_body,
                    )
                    if recovered is not None:
                        runner_result = recovered
                if await _parent_has_no_runner_to_notify(conv, runner_result, conversation_store):
                    # The status is stored above; the child's runner keeps the result.
                    _logger.info(
                        "Sub-agent %s finished; its parent %s has no runner to notify",
                        session_id,
                        conv.parent_conversation_id,
                        extra=debug_event(
                            "subagent_status_parent_not_notified",
                            session_id=session_id,
                            parent_session_id=conv.parent_conversation_id,
                            status=status,
                            reason=_PARENT_HAS_NO_RUNNER,
                        ),
                    )
                    return {
                        "queued": False,
                        "parent_notified": False,
                        "reason": _PARENT_HAS_NO_RUNNER,
                    }
                _require_external_status_forward(
                    session_id,
                    status,
                    runner_result,
                )
            return {"queued": False}
        if body.type == _EXTERNAL_BACKGROUND_WORK_TYPE:
            # Sidebar flag and composer tally: no status edge, so the turn status
            # stays as reported. A post may carry either or both.
            running = body.data.get("running")
            raw_count = body.data.get("background_task_count")
            if (running is not None or raw_count is None) and not isinstance(running, bool):
                raise OmnigentError(
                    f"external_background_work requires data.running to be a boolean; "
                    f"got {running!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            reported_at = body.data.get("reported_at")
            if reported_at is not None and (
                not isinstance(reported_at, int)
                or isinstance(reported_at, bool)
                or reported_at < 0
            ):
                raise OmnigentError(
                    f"external_background_work requires data.reported_at to be a non-negative "
                    f"integer; got {reported_at!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            if raw_count is not None and (
                not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count < 0
            ):
                raise OmnigentError(
                    f"external_background_work requires data.background_task_count to be "
                    f"a non-negative integer; got {raw_count!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            reporter = _reporting_runner_id(request)
            if reporter is not None and conv.runner_id != reporter:
                # A late report from a runner the session left must not overwrite its replacement.
                raise OmnigentError(
                    "session is not bound to this runner", code=ErrorCode.FORBIDDEN
                )
            if handoff_count(session_id) != handoffs_at_request:
                # Handed to another replica mid-request: the runner retries there.
                raise OmnigentError(
                    "the session moved to another server replica; retry the report",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if running is not None:
                written = _set_background_work_running(
                    session_id,
                    running,
                    runner_id=reporter,
                    handoffs=handoffs_at_request,
                    # Only the session's runner orders its reports; another caller's
                    # time could otherwise hold back every later report from the runner.
                    reported_at=reported_at if reporter is not None else None,
                )
                # Acknowledge only a stored report, so the runner retries one that was not.
                if written is not None and await asyncio.wrap_future(written) is not True:
                    raise OmnigentError(
                        "the background-work report was not stored; retry it",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            if raw_count is not None:
                _set_background_tasks(
                    session_id,
                    raw_count,
                    _parse_background_tasks(body.data.get("background_tasks")),
                )
            return {"queued": False}
        if body.type == _EXTERNAL_COMPACTION_STATUS_TYPE:
            # Terminal-observed compaction edge (claude-native forwarder):
            # republish as the standard compaction SSE so the web UI
            # spinner brackets Claude's real terminal compaction. No token
            # count is available here — the context ring is updated
            # separately by external_session_usage — so completed carries
            # total_tokens=None.
            compaction_status = body.data.get("status")
            if compaction_status not in _EXTERNAL_COMPACTION_STATUS_VALUES:
                raise OmnigentError(
                    f"external_compaction_status requires data.status in "
                    f"{sorted(_EXTERNAL_COMPACTION_STATUS_VALUES)}; got {compaction_status!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            if compaction_status == "in_progress":
                _publish_compaction_in_progress(session_id)
            elif compaction_status == "completed":
                _publish_compaction_completed(session_id, None)
            else:
                _publish_compaction_failed(session_id)
            return {"queued": False}
        if body.type == _EXTERNAL_MCP_STARTUP_TYPE:
            # Harness MCP-server startup progress (codex-native forwarder):
            # republish as a ``session.mcp_startup`` SSE so the web UI shows
            # per-server startup state while the harness boots. Malformed
            # entries are rejected at the boundary — a bogus map would only
            # strand the UI's startup band.
            raw_servers = body.data.get("servers")
            if not isinstance(raw_servers, dict):
                raise OmnigentError(
                    "external_mcp_startup requires data.servers to be an object "
                    f"mapping server names to startup records; got {raw_servers!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            mcp_servers: dict[str, McpServerStartup] = {}
            for server_name, record in raw_servers.items():
                record_status = record.get("status") if isinstance(record, dict) else None
                if not (
                    isinstance(server_name, str)
                    and server_name
                    and isinstance(record_status, str)
                    and record_status in _EXTERNAL_MCP_STARTUP_STATUS_VALUES
                ):
                    raise OmnigentError(
                        "external_mcp_startup server records require a status in "
                        f"{sorted(_EXTERNAL_MCP_STARTUP_STATUS_VALUES)}; got "
                        f"{server_name!r}: {record!r}",
                        code=ErrorCode.INVALID_INPUT,
                    )
                record_error = record.get("error")
                mcp_servers[server_name] = McpServerStartup(
                    status=cast(
                        Literal["starting", "ready", "failed", "cancelled"],
                        record_status,
                    ),
                    error=record_error if isinstance(record_error, str) and record_error else None,
                )
            _publish_mcp_startup(session_id, mcp_servers)
            return {"queued": False}
        if body.type == _EXTERNAL_PULL_REQUESTS_TYPE:
            await _store_reported_pull_requests(request, session_id, conv, user_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_USAGE_TYPE:
            # Persist the harness-reported cumulative usage so the
            # tool-call cost gate can read the running
            # ``total_cost_usd`` on the next tool call. (Cost budgets
            # now enforce at ``tool_call`` via the PreToolUse hook, not
            # post-hoc here — a logged output cannot be un-logged.)
            await _persist_external_session_usage(
                session_id,
                body,
                conversation_store,
                conv,
                user_id,
                _tel_parse_installation_id(request.headers.get(_TEL_INSTALLATION_ID_HEADER)),
            )
            return {"queued": False}
        if body.type == _EXTERNAL_MODEL_CHANGE_TYPE:
            await _persist_external_model_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE:
            await _persist_external_permission_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_TITLE_TYPE:
            await _persist_external_session_title(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_MODEL_OPTIONS_TYPE:
            _persist_external_model_options(session_id, conv, body)
            return {"queued": False}
        if body.type == _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE:
            await _persist_external_reasoning_effort_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE:
            await _persist_external_codex_collaboration_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE:
            await _persist_external_codex_approval_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_TODOS_TYPE:
            await _handle_external_session_todos(session_id, body, conversation_store)
            return {"queued": False}
        if body.type == _EXTERNAL_SUBAGENT_START_TYPE:
            child_id = await _persist_external_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the claude-native forwarder so it can address
            # subsequent ``external_conversation_item`` /
            # ``external_session_status`` events to the child id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE:
            child_id = await _persist_external_antigravity_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the agy reader so it can mirror the child cascade's
            # steps into this id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_CODEX_SUBAGENT_START_TYPE:
            child_id = await _persist_external_codex_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
                allow_side_chat=_has_bound_runner_authority(request, conv)
                or await asyncio.to_thread(
                    _is_session_owner,
                    user_id,
                    conv,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
            )
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_DEVIN_SUBAGENT_START_TYPE:
            child_id = await _persist_external_devin_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the devin-native forwarder so it can post the
            # reconstructed sub-agent transcript into the child id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_ACP_SUBAGENT_START_TYPE:
            child_id = await _persist_external_acp_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the runner so it can address the sub-agent's transcript
            # items and its completion status to the child id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == "function_call_output":
            # A client-side tool's result tunneling back to a parked turn.
            # The harness scaffold resolves the parked tool Future on a
            # ``tool_result`` event (ToolResultEvent {call_id, output}), so
            # translate the session-API ``function_call_output`` into that
            # wire shape and forward to the bound runner, which relays it
            # verbatim to the parked harness. Mirrors the runner's own
            # dispatch_tool_locally tool_result post; the output here came
            # from the caller (a client-side tool) instead of a local
            # dispatch. ``parse_item_data`` above already validated the
            # payload against ``FunctionCallOutputData`` (call_id: str,
            # output: str), so both fields are present strings. Stale
            # call_ids no-op at the scaffold; the harness re-emits the
            # completed function_call + output on resume, so history is
            # written through the normal stream path (no separate persist).
            runner_client = await _get_runner_client(session_id, runner_router)
            if runner_client is None:
                raise OmnigentError(
                    "No runner bound to this session; cannot deliver the tool result.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            try:
                await runner_client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "tool_result",
                        "call_id": body.data["call_id"],
                        "output": body.data["output"],
                    },
                    timeout=10.0,
                )
            except (httpx.HTTPError, ConnectionError) as exc:
                # Fail loud (503), not best-effort: unlike the advisory
                # interrupt-forward, a dropped tool_result leaves the parked
                # turn hanging until it times out. Surfacing the failure lets
                # the caller retry the delivery (the scaffold no-ops if a
                # retry double-delivers a now-stale call_id).
                raise OmnigentError(
                    "Failed to deliver the tool result to the session runner.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                ) from exc
            return {"queued": True, "item_id": body.data["call_id"]}
        if forwarding_source_id is not None:
            forwarding_client = await _get_runner_client(
                session_id, runner_router, conversation=conv
            )
            if forwarding_client is None:
                host = await _raise_if_runner_on_another_replica(
                    conv, request.app.state, conversation_store
                )
                from omnigent.server.routes._host_launch import _deployment_is_sharded
                from omnigent.server.routes._sessions.orchestration import (
                    _raise_if_managed_wake_misses_host_tunnel,
                )

                # A forward that won't start the Lead now, as one is running or backing off,
                # needs no routing check before its refusal.
                if (
                    host is not None
                    and host.host_id == conv.host_id
                    and _deployment_is_sharded()
                    and wake_due(conv.id)
                ):
                    # A start must run where the host's tunnel lands: re-address the forward first.
                    await _raise_if_managed_wake_misses_host_tunnel(
                        conv=conv, host=host, request=request, app_state=request.app.state
                    )
                start_session_wake(
                    conv,
                    request.app.state,
                    conversation_store,
                    runner_router,
                    request=cast(Request, request),
                    failure_message="Could not start Lead session %s for a Slack request",
                )
                await refuse_forwarding_unavailable()
            # The Lead is reachable again, however it came up: an older failed start no longer
            # holds back the next one.
            wake_start_failures.pop(conv.id, None)
            # A connected Lead this server hasn't set up since restarting is set up below.
        start_fire_stage("runner_start", session_id=session_id)
        # Whether the runner was initially unavailable or was woken below. In
        # that case the session-init handshake may still be racing the first
        # message, even if we reused the original binding instead of launching
        # a replacement.
        _runner_needs_session_init = False
        woken_from = None
        # Item event (message, function_call_output, etc.).
        if (
            forwarding_source_id is None
            and conv.host_id is not None
            and await _await_managed_launch_for_send(
                _maybe_wake_stale_resumable_managed_sandbox(
                    session_id=session_id,
                    conv=conv,
                    app_state=request.app.state,
                    conversation_store=conversation_store,
                    request=request,
                    launch_wait_s=_peer_wake_wait_s(peer_message, request.headers),
                ),
                headers=request.headers,
            )
        ):
            # A resumable managed wake may have re-launched the runner and
            # updated liveness while this handler was holding an old row.
            conv_after_wake = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
            )
            if conv_after_wake is None:
                raise _session_not_found()
            woken_from, conv = conv, conv_after_wake
            _runner_needs_session_init = True
        runner_client = await _get_runner_client(session_id, runner_router, conversation=conv)
        dispatch_conv = conv if runner_client is not None else None
        if runner_client is None:
            await refuse_forwarding_unavailable()
        # Managed-launch rendezvous: a ``host_type="managed"`` create
        # returns before the sandbox exists, so the first message (the
        # Web UI auto-sends the composer prompt right after navigate)
        # can land while the background provision is still running.
        # Instead of failing with "no runner bound", wait for the
        # launch to settle: success leaves the session host-bound with
        # its runner tunnel already up (the background task awaits
        # it), failure surfaces the recorded reason.
        if runner_client is None and conv.host_id is None:
            _managed_tracker = getattr(request.app.state, "managed_launches", None)
            _managed_launch = (
                _managed_tracker.get(session_id) if _managed_tracker is not None else None
            )
            if _managed_launch is not None and not (
                _managed_launch.settled.is_set() and conv.runner_id is not None
            ):
                await _await_managed_launch_for_send(
                    _await_settled_managed_launch(_managed_launch, conv, conversation_store),
                    headers=request.headers,
                )
                # The launch bound host_id / workspace / runner_id to
                # the row after this handler's fetch — re-read so the
                # resolution below sees the bound runner.
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is None:
                    raise _session_not_found()
                runner_client = await _get_runner_client(session_id, runner_router)
            elif (reason := failed_managed_launch_reason(conv)) is not None:
                raise _managed_launch_failed(reason)
        # Check for a wrong-replica routing miss before attempting healing or
        # dispatch. The runner tunnel is registered on the same replica as its
        # host; when the tunnel is absent here but the host is live elsewhere,
        # the request landed on the wrong replica (a hostless sub-agent child
        # resolves to its ancestor's host). Signal this to the client so it
        # re-addresses rather than healing against this replica's registry.
        if runner_client is None:
            await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        if runner_client is None and conv.kind == "sub_agent":
            # A sub-agent copies its parent's runner_id at creation and is
            # never repointed when the parent's runner is relaunched.  If the
            # runner is dead, repair the stale binding via the ancestor chain,
            # relaunching the root's runner when no ancestor runner is live,
            # and continue through the normal init+dispatch flow.
            healed_client = await _reattach_subagent_runner(
                conv,
                app_state=request.app.state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
                request=request,
            )
            if healed_client is not None:
                runner_client = healed_client
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is None:
                    raise _session_not_found()
                # For native-terminal sub-agents (pi-native, claude-native)
                # the runner must initialize the child's terminal session.
                # For SDK/non-native sub-agents the parent runner already
                # holds the child's state — no re-initialization needed.
                _runner_needs_session_init = await native_terminal(conv)
        if runner_client is None:
            # Side chats share the source's runner and have no host. A categorical
            # source relaunch refusal consumes the message with its actionable
            # reason, like the host-bound relaunch below.
            try:
                runner_client, conv = await _recover_side_chat_runner_via_source(
                    conv,
                    request=request,
                    app_state=request.app.state,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    user_id=user_id,
                    permission_store=permission_store,
                    raise_host_refusal=True,
                )
            except OmnigentError as exc:
                if exc.code not in (
                    ErrorCode.HARNESS_NOT_CONFIGURED,
                    ErrorCode.WORKSPACE_MISSING,
                ):
                    raise
                refusal_code = (
                    _HARNESS_NOT_CONFIGURED_ERROR_CODE
                    if exc.code == ErrorCode.HARNESS_NOT_CONFIGURED
                    else _WORKSPACE_MISSING_ERROR_CODE
                )
                item_id = await _persist_host_launch_failure_turn(
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    str(exc),
                    runner_router,
                    created_by=created_by,
                    host_error_code=refusal_code,
                )
                activity.attributes["outcome"] = "persisted_as_failure"
                return _rejected_reply(item_id, str(exc))
            if runner_client is not None:
                # The source's runner has never initialized this side chat.
                _runner_needs_session_init = True
        # Track the host's launch verdict for the unavailable response below.
        relaunched_runner_id: str | None = None
        relaunched_launch_acknowledged = False
        relaunched_launch_refused = False
        # The host's launch-refusal reason and whether THIS requester may
        # see it verbatim. Kept out of runner_exit_reports on purpose: that
        # store also feeds the unscoped session-snapshot path
        # (last_task_error), which would hand every read-level collaborator
        # the raw host text the 503 below deliberately owner-scopes.
        relaunch_refusal_reason: str | None = None
        relaunch_refusal_visible = False
        host_wait_started = time.monotonic()
        _host_conn: HostConnection | None = None
        if runner_client is None and conv.host_id is not None:
            known_exit = (
                runner_exit_reports.get(conv.runner_id)
                if runner_exit_reports is not None and conv.runner_id is not None
                else None
            )
            offline_before_grace = (
                await _session_offline_host_id(
                    conv,
                    request.app.state,
                    conversation_store,
                )
                if known_exit is None
                else None
            )
            _tunnel_registry = getattr(request.app.state, "tunnel_registry", None)
            _grace_host_reg = cast(
                HostRegistry | None,
                getattr(request.app.state, "host_registry", None),
            )
            _grace_host_conn = (
                _grace_host_reg.get(conv.host_id) if _grace_host_reg is not None else None
            )
            # A just-created host session already has a runner_id before
            # the runner's tunnel is registered. The Web UI can post the
            # first message during that gap; wait briefly for the pinned
            # runner before treating it as dead and replacing it — but end
            # that wait early when the runner is not actually coming. The
            # host owns runner-process liveness (it holds the Popen), so we
            # race a ``host.runner_status`` query against the connect grace:
            # a booting runner connects (or reads "alive") and we forward,
            # while one that was stopped, crashed, or lost to a host restart
            # reads "dead"/"unknown" and cuts the wait short so the relaunch
            # below runs at once. A host still offline skips this redundant
            # runner wait; one that returned during the liveness lookup gets
            # the ordinary query/grace. Pending sign-in retains the input.
            from omnigent.server.routes import sessions as _sf

            if (
                conv.runner_id is not None
                and (offline_before_grace is None or _grace_host_conn is not None)
                and _sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S > 0
            ):
                _logger.info(
                    "Waiting up to %.1fs for host-bound runner %s to register "
                    "for session %s before relaunch",
                    _sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                    conv.runner_id,
                    session_id,
                    extra={"session_id": session_id},
                )
                if _grace_host_reg is not None and _grace_host_conn is not None:
                    runner_client = await _wait_for_host_bound_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_registry,
                        runner_id=conv.runner_id,
                        timeout_s=_sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                        runner_exit_reports=runner_exit_reports,
                        host_conn=_grace_host_conn,
                        host_registry=_grace_host_reg,
                        conversation_store=conversation_store,
                        # A live runner gets a replacement's budget: relaunching one
                        # whose tunnel is throttled stops it and fails waiting messages.
                        alive_timeout_s=_relaunch_connect_timeout_s(acknowledged=True),
                    )
                else:
                    # Host tunnel absent: no one to query, so this is the
                    # plain connect grace (unchanged pre-existing behavior).
                    runner_client = await _wait_for_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_registry,
                        runner_id=conv.runner_id,
                        timeout_s=_sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                        runner_exit_reports=runner_exit_reports,
                    )
            # Relaunch on the session's host after runner recovery fails.
            # An absent host needs its own grace before it can spawn a runner.
            # Cleanup's guard still decides from the read a wake started from.
            launch_read = guarded_launch_read(
                getattr(request.app.state, "factory", None), woken_from
            )
            _host_reg = getattr(request.app.state, "host_registry", None)
            if runner_client is None and _host_reg is not None:
                _host_conn = _host_reg.get(conv.host_id)
                if _host_conn is None:
                    if await _await_managed_launch_for_send(
                        _maybe_relaunch_managed_sandbox(
                            session_id=session_id,
                            conv=conv,
                            app_state=request.app.state,
                            conversation_store=conversation_store,
                            request=request,
                            launch_wait_s=_peer_wake_wait_s(peer_message, request.headers),
                            original_launch=launch_read,
                        ),
                        headers=request.headers,
                    ):
                        conv_after_relaunch = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if conv_after_relaunch is None:
                            raise _session_not_found()
                        conv = conv_after_relaunch
                        runner_client = await _get_runner_client(session_id, runner_router)
                    else:
                        _logger.info(
                            "Waiting up to %.0fs for host %s to reconnect for session %s",
                            _sf._HOST_RECONNECT_GRACE_S,
                            conv.host_id,
                            session_id,
                        )
                        _host_conn = await _wait_for_host_reconnect(
                            conv.host_id,
                            _host_reg,
                            _tunnel_registry,
                            runner_id=conv.runner_id,
                            timeout_s=_sf._HOST_RECONNECT_GRACE_S,
                        )
                        # A surviving or concurrently replaced runner may have
                        # connected during the host grace; reuse it if available.
                        fresh_conv = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if fresh_conv is None:
                            raise _session_not_found()
                        runner_client = await _get_runner_client(
                            session_id, runner_router, conversation=fresh_conv
                        )
                        # The launch helper needs the original offline binding
                        # to recognize and join a concurrent replacement launch.
                        if runner_client is not None:
                            conv = fresh_conv
                if runner_client is None and _host_conn is not None:
                    launch_attempt = await _launch_runner_on_host(
                        conv,
                        conversation_store,
                        _host_reg,
                        _host_conn,
                        **({"original_launch": launch_read} if launch_read else {}),
                    )
                    from omnigent.server.managed_hosts import is_move_claim

                    if is_move_claim(launch_attempt.runner_id):
                        # A move claimed the session after this message was
                        # checked against its startup: wait for the sandbox,
                        # like a message sent once the move had started.
                        moving = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if moving is None:
                            raise _session_not_found()
                        if (held := await wait_for_startup(moving)) is not None:
                            return held
                    host_error_code = _classify_launch_refusal(
                        launch_attempt.error_code,
                        launch_attempt.error,
                        conv.workspace,
                    )
                    host_error: str | None = launch_attempt.error
                    if host_error_code == _WORKSPACE_MISSING_ERROR_CODE:
                        # Rebuild from the authorized session row instead
                        # of reflecting arbitrary host-provided text.
                        host_error = _workspace_missing_message(conv.workspace)
                    if host_error_code is not None:
                        if isinstance(request, StartupInputContext):
                            raise OmnigentError(
                                host_error or "The host refused to launch the session",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                        # No runner can connect after either safe categorical
                        # refusal. Consume the message and record the actionable
                        # reason instead of waiting into a generic unavailable
                        # response. The binding stays for a later retry.
                        item_id = await _persist_host_launch_failure_turn(
                            session_id,
                            conv,
                            body,
                            conversation_store,
                            host_error,
                            runner_router,
                            created_by=created_by,
                            host_error_code=host_error_code,
                        )
                        activity.attributes["outcome"] = "persisted_as_failure"
                        return _rejected_reply(
                            item_id, _host_launch_failure_message(host_error, host_error_code)
                        )
                    relaunched_runner_id = launch_attempt.runner_id
                    relaunched_launch_acknowledged = launch_attempt.acknowledged
                    if launch_attempt.error or launch_attempt.error_code:
                        # The host answered "failed" without a recognized
                        # category: no runner is coming. Keep the host's
                        # reason in locals for the raise below — recording it
                        # in runner_exit_reports would leak it to non-owners
                        # via the unscoped snapshot read — and skip the
                        # pointless connect wait. Visibility mirrors
                        # RunnerExitReports.get_visible: unauthenticated
                        # deployments and the host owner see the reason;
                        # other session viewers get the phase-level cause.
                        relaunched_launch_refused = True
                        relaunch_refusal_reason = launch_attempt.error
                        relaunch_refusal_visible = (
                            user_id is None
                            or _host_conn.owner is None
                            or _host_conn.owner == user_id
                        )
            if (
                runner_client is None
                and relaunched_runner_id is not None
                and not relaunched_launch_refused
            ):
                relaunch_connect_timeout_s = _relaunch_connect_timeout_s(
                    acknowledged=relaunched_launch_acknowledged
                )
                _logger.info(
                    "Waiting up to %.0fs for host %s to spawn a runner for session %s",
                    relaunch_connect_timeout_s,
                    conv.host_id,
                    session_id,
                )
                assert _host_conn is not None and _host_reg is not None
                runner_client = await _wait_for_host_bound_runner_client(
                    session_id,
                    runner_router,
                    _tunnel_registry,
                    runner_id=relaunched_runner_id,
                    timeout_s=relaunch_connect_timeout_s,
                    runner_exit_reports=runner_exit_reports,
                    host_conn=_host_conn,
                    host_registry=_host_reg,
                    conversation_store=conversation_store,
                )
            if runner_client is None:
                _runner_needs_session_init = False
            else:
                _runner_needs_session_init = True
        if runner_client is None and not relaunched_launch_refused:
            # Binding and tunnel registration can change during a lookup or
            # connect wait. Resolve once more from the same fresh row we dispatch.
            fresh_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if fresh_conv is None:
                raise _session_not_found()
            runner_client = await _get_runner_client(
                session_id, runner_router, conversation=fresh_conv
            )
            if runner_client is None:
                await _raise_if_runner_on_another_replica(
                    fresh_conv, request.app.state, conversation_store
                )
                expected_runner_id = relaunched_runner_id or conv.runner_id
                if fresh_conv.runner_id is not None and fresh_conv.runner_id != expected_runner_id:
                    # A concurrent rebind invalidated this request's routing.
                    # Retry without attributing the old runner's stamp to the new one.
                    raise OmnigentError(
                        "session runner binding changed during dispatch; retry",
                        code=ErrorCode.WRONG_REPLICA,
                    )
                await _raise_if_runner_re_tunnelled_to_another_replica(
                    session_id, expected_runner_id, conversation_store
                )
            conv = fresh_conv
            _runner_needs_session_init = runner_client is not None and (
                conv.kind != "sub_agent" or await native_terminal(conv)
            )
        if runner_client is None:
            # A native terminal-session message must NOT be silently dropped
            # when no runner is reachable. Persist a definitive runner failure
            # with the input so it survives reload. A confirmed-offline host is
            # different: no launch verdict exists, so refuse without recording
            # the input and let the caller retry it after reconnect.
            if body.type == "message" and await native_terminal(conv):
                exit_cause = (
                    runner_exit_reports.get(conv.runner_id)
                    if runner_exit_reports is not None and conv.runner_id is not None
                    else None
                )
                # A side chat runs on its source's runner, so the source decides
                # whether that runner can come back.
                side_chat_source = await _unrecoverable_side_chat_source(
                    conv, conversation_store, runner_router
                )
                runner_owner = side_chat_source or conv
                # A launch the host acknowledged or refused reached the host,
                # so only a host still missing from this server reads as offline.
                offline_host_id = (
                    await _session_offline_host_id(
                        runner_owner,
                        request.app.state,
                        conversation_store,
                    )
                    if not exit_cause
                    and not relaunched_launch_acknowledged
                    and not relaunched_launch_refused
                    else None
                )
                host_offline = offline_host_id is not None
                if (
                    conv.host_id is not None
                    and conv.kind != "sub_agent"
                    and not exit_cause
                    and not host_offline
                    and not relaunched_launch_acknowledged
                    and not relaunched_launch_refused
                ):
                    # A connected host that never took the launch shows no runner failed
                    # to start. Refuse the send so the client keeps the message, as for a
                    # dropped tunnel, instead of consuming it into a failed turn.
                    raise OmnigentError(
                        "The host for this session is not responding. "
                        "Wait for it to reconnect and send the message again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if (
                    runner_owner.host_id is None
                    and runner_owner.runner_id is not None
                    and runner_owner.kind != "sub_agent"
                    and (
                        side_chat_source is not None
                        or (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY) != "1"
                    )
                    and not exit_cause
                ):
                    # A runner bound without a host (a local terminal) can't be relaunched;
                    # refuse so the client keeps the message.
                    agent = await asyncio.to_thread(_native_coding_agent_for_session, runner_owner)
                    raise OmnigentError(
                        _hostless_runner_gone_message(
                            runner_owner, agent, side_chat=side_chat_source is not None
                        ),
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if offline_host_id is not None:
                    _refuse_offline_host_send(
                        headers=request.headers,
                        session_id=session_id,
                        runner_id=relaunched_runner_id or conv.runner_id,
                        host_id=offline_host_id,
                        waited_s=time.monotonic() - host_wait_started,
                    )
                if exit_cause:
                    failure_message = exit_cause
                else:
                    failure_message = (
                        "The runner for this session is not available — "
                        "it may have failed to start. See the host logs."
                    )
                if isinstance(request, StartupInputContext):
                    # Raise without persisting: the saved input fails once via its delivery path.
                    raise OmnigentError(failure_message, code=ErrorCode.RUNNER_UNAVAILABLE)
                offline_error = ErrorData(
                    source="execution",
                    code="runner_failed_to_start",
                    message=failure_message,
                )
                item_id = await _persist_native_terminal_failure(
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    offline_error,
                    runner_router,
                    created_by=created_by,
                )
                activity.attributes["outcome"] = "persisted_as_failure"
                return _rejected_reply(item_id, offline_error.message)
            # Raise so the Omnigent server doesn't persist an item the
            # harness will never see. Other event paths (interrupt,
            # approval) are best-effort and silently skip when no
            # runner is bound — item events can't, because that
            # would desync conversation store and harness state.
            if relaunched_runner_id:
                # The wait can end on a dead status before the runner's exit report arrives.
                if not relaunched_launch_refused:
                    await _await_exit_report(relaunched_runner_id, runner_exit_reports)
                # Name the failed phase to users and log a correlated ERROR.
                exit_report = (
                    runner_exit_reports.get(relaunched_runner_id)
                    if runner_exit_reports is not None
                    else None
                )
                # Host-produced log tails are owner-visible only; other
                # viewers receive the phase, while operators get the full log.
                visible_report = (
                    runner_exit_reports.get_visible(relaunched_runner_id, user_id)
                    if runner_exit_reports is not None
                    else None
                )
                if relaunched_launch_refused:
                    # The host answered "failed": no runner process started.
                    event_name = "runner_launch_failed"
                    log_detail = "the host reported the launch failed" + (
                        f": {relaunch_refusal_reason}" if relaunch_refusal_reason else ""
                    )
                    if relaunch_refusal_reason and relaunch_refusal_visible:
                        launch_detail = (
                            f"the host reported the launch failed: {relaunch_refusal_reason}"
                        )
                    else:
                        launch_detail = (
                            "the host reported the launch failed. The reason "
                            "is in the daemon log on the host, visible to the "
                            "host owner."
                        )
                    launch_message = (
                        f"The host could not start runner {relaunched_runner_id} "
                        f"for this session — {launch_detail}"
                    )
                elif exit_report:
                    event_name = "runner_never_connected"
                    log_detail = f"the runner exited before connecting: {exit_report}"
                    if visible_report:
                        launch_detail = f"the runner exited before connecting: {visible_report}"
                    else:
                        launch_detail = (
                            "the runner exited before connecting. The exit "
                            "report is in the runner log on the host, visible "
                            "to the host owner."
                        )
                    launch_message = (
                        f"The host launched runner {relaunched_runner_id} for "
                        f"this session, but {launch_detail}"
                    )
                elif relaunched_launch_acknowledged:
                    event_name = "runner_never_connected"
                    launch_detail = (
                        "it never connected to the server within "
                        f"{_relaunch_connect_timeout_s(acknowledged=True):.0f}s — the "
                        "runner process may be hung or unable to reach the "
                        "server. Check the runner log on the host."
                    )
                    log_detail = launch_detail
                    launch_message = (
                        f"The host launched runner {relaunched_runner_id} for "
                        f"this session, but {launch_detail}"
                    )
                else:
                    # No host acknowledgment: do not claim a launch happened.
                    event_name = "runner_never_connected"
                    launch_detail = (
                        "the host never confirmed the launch and no runner "
                        "connected to the server within "
                        f"{_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S:.0f}s. "
                        "Check the daemon and runner logs on the host."
                    )
                    log_detail = launch_detail
                    launch_message = (
                        f"The host was asked to launch runner "
                        f"{relaunched_runner_id} for this session, but "
                        f"{launch_detail}"
                    )
                _logger.error(
                    "Runner %s for session %s did not become available after a "
                    "relaunch on host %s; failing the send as runner_unavailable (%s)",
                    relaunched_runner_id,
                    session_id,
                    conv.host_id,
                    log_detail,
                    extra=debug_event(
                        event_name,
                        session_id=session_id,
                        runner_id=relaunched_runner_id,
                        host_id=conv.host_id,
                    ),
                )
                raise OmnigentError(
                    launch_message,
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            raise OmnigentError(
                "No runner bound for session",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if dispatch_conv is None:
            dispatch_conv = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
        if dispatch_conv is None:
            raise _session_not_found()
        conv = dispatch_conv
        if human_input:
            await _end_run_pull_request_turn(request.app, session_id, conv.labels)
        # A human's next turn ends attribution from an earlier continuation.
        # Leave a newer fire or a prompt still being dispatched untouched.
        pending_run_finished = False
        if (
            interactive_run_id
            and SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + interactive_run_id in conv.labels
        ):
            scheduled_store = getattr(request.app.state, "scheduled_task_store", None)
            if scheduled_store is not None:
                pending_run = await asyncio.to_thread(scheduled_store.get_run, interactive_run_id)
                pending_run_finished = pending_run is not None and pending_run.status not in {
                    "scheduled",
                    "starting",
                    "running",
                }
        if interactive_run_id and await asyncio.to_thread(
            conversation_store.clear_scheduled_run_label,
            session_id,
            interactive_run_id,
            pending_run_finished=pending_run_finished,
        ):
            conv.labels.pop(SCHEDULED_TASK_RUN_LABEL_KEY, None)
        # Recheck the bound runtime: forks and host restarts can change it
        # after upload, while retained history still needs these files.
        if body.type in ("message", _SLASH_COMMAND_TYPE) and await native_terminal(conv):
            content = body.data.get("content")
            attachment = await asyncio.to_thread(
                _filesystem_attachment_in_history,
                session_id,
                conversation_store,
                file_store,
                content=content if isinstance(content, list) else [],
            )
            if attachment is not None:
                from omnigent.inner.native_attachments import CAP_FILESYSTEM_ATTACHMENT_DELIVERY

                await unless_forward_unavailable(
                    asyncio.to_thread(
                        require_filesystem_attachment_runtime,
                        host_id=conv.host_id,
                        runner_id=conv.runner_id,
                        host_registry=getattr(request.app.state, "host_registry", None),
                        tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
                        runner_router=runner_router,
                        # Retained files only need restoring; files sent now must
                        # also reach the harness as files.
                        capability=(
                            CAP_FILESYSTEM_ATTACHMENT_DELIVERY
                            if outgoing_needs_delivery_capability
                            else None
                        ),
                    )
                )
        native_terminal_ready = False
        initializer = getattr(request.app.state, "runner_session_initializer", None)
        # Codex child turns run on a thread in the parent's app-server, not their own session.
        codex_child_turn = body.type == "message" and _codex_side_chat_thread_id(conv) is not None
        if not codex_child_turn and (
            _runner_needs_session_init
            or (
                conv.runner_id is not None
                and await native_terminal(conv)
                and initializer is not None
                and not initializer.is_initialized(conv, runner_client)
            )
        ):
            # Idle reconnects defer initialization until the next interaction.
            # The initializer coalesces completed handshakes for this generation.
            # Input is already persisted; only this forward should start its turn.
            native_terminal_ready = await unless_forward_unavailable(
                _ensure_runner_session_initialized(
                    session_id,
                    conv,
                    runner_client,
                    conversation_store,
                    initializer=initializer,
                    suppress_recovery_turn=True,
                    # A forward is refused for a retry, not saved as a failed turn.
                    raise_on_failure=forwarding_source_id is not None,
                    trigger="web_message",
                )
            )
        await unless_forward_unavailable(
            _ensure_runner_relay_ready(
                session_id,
                conv.runner_id,
                runner_client,
                conversation_store,
                conversation=conv,
            )
        )
        if (
            forwarding_source_id is not None
            and not native_terminal_ready
            and body.type == "message"
            and await native_terminal(conv)
        ):
            # Ready the terminal once, without the reconnect wait: a forward is retried instead.
            terminal = await unless_forward_unavailable(
                _ensure_native_terminal_ready(runner_client, session_id, conv)
            )
            if terminal.error is not None:
                await refuse_forwarding_unavailable()
            if terminal.policy_notice is not None:
                # The runner reports this once, so it's saved here, not left to dispatch.
                await _persist_native_policy_notice(
                    session_id, conversation_store, terminal.policy_notice
                )
            native_terminal_ready = True
        if message_agent is not None and message_agent.id == conv.agent_id:
            _agent = message_agent
        else:
            _agent = (
                await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
            )
        # Determine whether the agent has MCP servers so the runner's
        # proxy_stream handler knows to initialise ProxyMcpManager.
        # agent_cache.load() is O(1) on a warm in-memory cache; the
        # asyncio.to_thread wrapper covers the rare cold-cache path
        # where the bundle is extracted from disk for the first time.
        _has_mcp_servers = False
        # Whether the spec selects Genie, so an unflagged session's turn names Full Access.
        _runs_genie = False
        _legacy_skill_names: dict[str, str] = {}
        if _agent is not None and agent_cache is not None and _agent.bundle_location:
            try:
                _loaded_agent = await asyncio.to_thread(
                    agent_cache.load,
                    _agent.id,
                    _agent.bundle_location,
                    expand_env=_agent.operator_authored,
                )
                _has_mcp_servers = bool(
                    selected_mcp_spec(_loaded_agent.spec, conv.labels).mcp_servers
                )
                # A declared sub-agent session resolves skills from its own child spec.
                _skill_spec = _loaded_agent.spec
                if conv.sub_agent_name:
                    from omnigent.runtime.workflow import _find_spec_by_name

                    _skill_spec = (
                        _find_spec_by_name(_skill_spec, conv.sub_agent_name) or _skill_spec
                    )
                from omnigent.server.launch_resolver import _spec_harness

                _runs_genie = _spec_harness(_skill_spec) == "genie"
                _legacy_skill_names = {
                    skill.name: skill.display_name
                    for skill in _skill_spec.skills
                    if skill.display_name is not None
                }
            except Exception:
                _logger.warning(
                    "Failed to load agent spec for MCP hint for session=%s",
                    session_id,
                    exc_info=True,
                )
        if peer_message:
            current_source = await asyncio.to_thread(
                require_orchestration_source,
                cast(Request, request),
                user_id,
                conversation_store,
                permission_store,
                target_id=session_id,
                manager_alias=manager_alias,
            )
            await asyncio.to_thread(
                peer_message_context, request.app.state, current_source, session_id
            )
        start_fire_stage("prompt_prepare", session_id=session_id)
        pending_background_title = prepare_background_session_title(
            coordinator=background_title_coordinator,
            conversation=conv,
            event=body,
            enabled=background_session_titles_enabled(request.headers),
        )
        # Schedule display-name generation for child sessions (the
        # title coordinator skips children because their title is
        # the stable spawn-or-continue key).
        if (
            conv.parent_conversation_id is not None
            and conv.task_summary is None
            and background_title_coordinator is not None
        ):
            _prompt_for_display = background_title_prompt(body)
            if _prompt_for_display:
                schedule_background_child_task_summary(
                    coordinator=background_title_coordinator,
                    session_id=session_id,
                    prompt=_prompt_for_display,
                    agent_id=conv.agent_id,
                    sub_agent_name=conv.sub_agent_name,
                )
        if body.type == _SLASH_COMMAND_TYPE:
            if _agent is None:
                raise OmnigentError(
                    f"Session {session_id!r} has no agent; cannot run slash command",
                    code=ErrorCode.INVALID_INPUT,
                )
            if runner_router is not None:
                await asyncio.to_thread(runner_router.require_runtime_support, conv)
            item_id = await _dispatch_skill_slash_command_to_runner(
                session_id,
                conv,
                body,
                conversation_store,
                runner_client,
                agent=_agent,
                has_mcp_servers=_has_mcp_servers,
                runs_genie=_runs_genie,
                created_by=created_by,
                legacy_skill_names=_legacy_skill_names,
                startup_input=request if isinstance(request, StartupInputContext) else None,
            )
            if pending_background_title is not None:
                pending_background_title.schedule(expected_seed_title=conv.title)
            activity.attributes["outcome"] = "accepted"
            return {"queued": True, "item_id": item_id}
        if forwarding_cap is not None:
            if startup is None:
                raise OmnigentError(
                    "The forwarded input's cap cannot be saved", code=ErrorCode.FORBIDDEN
                )
            saved = await startup.enqueue(
                session_id,
                body,
                user_id=factory_message_actor if factory_message_actor is not None else user_id,
                headers=request.headers,
                first=False,
                user_authored=user_authored,
                factory_level_cap=forwarding_cap,
                factory_source_session_id=factory_source_session_id,
                factory_connection_delivery=connection_delivery,
            )
            if noted_forward is not None:
                from omnigent.factory.session_messaging import note_forward

                await asyncio.to_thread(note_forward, request.app.state.factory, noted_forward)
            await startup.deliver_pending(request.app, session_id, conv)
            return {
                "queued": True,
                "pending_id": pending_inputs.make_pending_id(session_id, saved.id),
            }
        runner_created_by = _has_runner_created_by_authority(request, conv)
        factory = getattr(request.app.state, "factory", None)
        factory_project = (
            await asyncio.to_thread(factory.session_events_project, conv.project_id)
            if not runner_created_by
            and factory is not None
            and conv.project_id is not None
            and factory.may_be_enabled()
            else None
        )
        factory_live = None if runner_created_by else factory_project is not None
        if body.question_wake is not None:
            from omnigent.server.child_questions import require_child_question_wake

            require_child_question_wake(session_id, body.question_wake)
        dispatch = await _dispatch_session_event_to_runner(
            session_id,
            conv,
            body,
            conversation_store,
            runner_client,
            agent_name=_agent.name if _agent else None,
            file_store=file_store,
            artifact_store=artifact_store,
            has_mcp_servers=_has_mcp_servers,
            runs_genie=_runs_genie,
            created_by=created_by,
            native_shell_authorized=native_shell_authorized,
            user_authored=user_authored,
            runner_router=runner_router,
            native_terminal_ready=native_terminal_ready,
            agent_revision=mcp_selection_revision(_agent.bundle_location, conv.labels)
            if _agent
            else None,
            background_titles_enabled=background_session_titles_enabled(request.headers),
            # Read only for the gateway-backing check that decides which router
            # serves this turn; absent, routing keeps its default posture.
            host_store=getattr(request.app.state, "host_store", None),
            # Read only to refuse a codex `/side` when the host is too old to fork
            # one; absent, the dispatch forwards as before.
            host_registry=getattr(request.app.state, "host_registry", None),
            startup_input=request if isinstance(request, StartupInputContext) else None,
            native_terminal=native_terminal,
            factory=factory,
            factory_live=factory_live,
            factory_project=factory_project,
            # Runner posts (sub-agent wake notices) are runtime status, not a person's message.
            sender_context=bool(factory_live),
            connection_delivery=connection_delivery,
        )
        if noted_forward is not None:
            from omnigent.factory.session_messaging import note_forward

            await asyncio.to_thread(note_forward, request.app.state.factory, noted_forward)
        if pending_background_title is not None:
            pending_background_title.schedule(expected_seed_title=conv.title)
        response: dict[str, Any] = {"queued": True}
        if dispatch.item_id is not None:
            response["item_id"] = dispatch.item_id
        # Native-terminal web message: hand back the pending-input id. It
        # identifies the snapshot's replayed bubble on rebind and is the
        # cleared_pending_id the consume event carries to drop it. Clients
        # may adopt it onto their optimistic bubble for id-based dedupe;
        # the first-party web client keeps its client temp id (React-key
        # stability) and relies on stableKey + FIFO instead.
        if dispatch.pending_id is not None:
            response["pending_id"] = dispatch.pending_id
        activity.attributes["outcome"] = "accepted" if dispatch.rejected is None else "rejected"
        if dispatch.rejected is not None:
            assert dispatch.item_id is not None  # the consumed message
            return {**response, **_rejected_reply(dispatch.item_id, dispatch.rejected)}
        return response

    if register_startup_dispatch is not None:
        register_startup_dispatch(_post_event_impl)

    if register_session_interrupt is not None:

        async def interrupt_session(
            request: Request | StartupInputContext,
            session_id: str,
            *,
            route_only: bool = False,
            require_confirmed_stop: bool = False,
            interrupt_target: Conversation | None = None,
        ) -> Any:
            if runner_router is None:
                raise OmnigentError("Runner unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
            conversation = interrupt_target or await asyncio.to_thread(
                conversation_store.get_conversation, session_id, label_keys=ROUTING_LABEL_KEYS
            )
            if conversation is not None and not conversation.runner_id:
                raise OmnigentError(
                    "This session isn't bound to a runner",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            await asyncio.to_thread(
                runner_router.client_for_session_control,
                session_id,
                conversation=conversation,
                label_keys=ROUTING_LABEL_KEYS,
                ancestry=request.ancestry if isinstance(request, InterruptContext) else None,
            )
            if route_only:
                return {}
            if require_confirmed_stop or isinstance(request, StartupInputContext):
                return await _post_event_impl(
                    request,
                    session_id,
                    SessionEventInput(type=_INTERRUPT_TYPE, data={}),
                    require_confirmed_stop=True,
                    interrupt_target=interrupt_target,
                )
            return await _post_events(
                request, session_id, SessionEventInput(type=_INTERRUPT_TYPE, data={})
            )

        register_session_interrupt(interrupt_session)

    if register_role_session_stop is not None:

        async def stop_role_session(
            request: Request,
            session_id: str,
            user_id: str,
            *,
            before_stop: Callable[[], Awaitable[None]] | None = None,
        ) -> None:
            await _post_event_impl(
                request,
                session_id,
                SessionEventInput(type=_STOP_SESSION_TYPE, data={}),
                acting_user_id=user_id,
                require_confirmed_stop=True,
                before_stop=before_stop,
            )

        register_role_session_stop(stop_role_session)

    # ── GET /sessions/{session_id}/stream ────────────────────────

    def _open_stream_access(
        user_id: str | None, session_id: str
    ) -> tuple[SessionAccess, Callable[[], Awaitable[bool]] | None]:
        """The stream's open check, and the recheck that ends a lost viewer's stream.

        Access follows the session's root. A recheck exists only while Factory may be on, for
        a filed root the viewer may not own and a viewer who isn't an admin. It reads only
        while the flag is on for the owner of the project the root was last read in, or the
        viewer's own if no project was read, and ends the stream only while the root's current
        project is a live Factory project.
        """
        from omnigent.server.permissions import check_session_access
        from omnigent.server.session_sharing import (
            factory_session_policy_enabled,
            factory_session_policy_enabled_for,
            project_policy_read_scope,
        )

        # Read once: with Factory off, opening checks access without collecting ancestry.
        gated = factory_session_policy_enabled()
        ancestry: dict[str, Conversation | None] | None = {} if gated else None
        # This one check's project reads name the owner whose flag gates the recheck.
        with project_policy_read_scope():
            access = require_access_and_level_sync(
                user_id,
                session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
                ancestry=ancestry,
            )
            root = access.conversation
            # An admin's open returns no row, and a top-level owner can't lose access.
            if (
                ancestry is None
                or permission_store is None
                or root is None
                or (root.parent_conversation_id is None and access.level == LEVEL_OWNER)
            ):
                return access, None
            while root is not None and root.parent_conversation_id is not None:
                root = ancestry.get(root.parent_conversation_id)
            if root is None or root.project_id is None:
                return access, None
            project = permission_store.session_policy_project(root.project_id)
        flag_user_id = user_id if project is None else project.user_id
        root_id = root.id

        def readable() -> bool:
            nonlocal flag_user_id
            # Fresh reads each pass, so another request's opt-out or refiling shows on the next.
            rows: dict[str, Conversation | None] = {}
            with project_policy_read_scope(fresh=True):
                allowed = check_session_access(
                    user_id,
                    root_id,
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                    label_keys=(),
                    ancestry=rows,
                )
                current = rows.get(root_id)
                # An admin passes before any row is read; a deleted root ends the stream.
                if current is None:
                    return allowed
                # The project the root is filed in now decides, and its owner gates the next pass.
                live = (
                    {}
                    if allowed or current.project_id is None
                    else permission_store.factory_projects([current.project_id])
                )
                project = (
                    None
                    if current.project_id is None
                    else permission_store.session_policy_project(current.project_id)
                )
            flag_user_id = user_id if project is None else project.user_id
            # Outside a live Factory project, a lost viewer keeps streaming.
            return allowed or not live

        async def recheck() -> bool:
            # Read the flag live each pass, so turning it off stops the reads.
            return not factory_session_policy_enabled_for(flag_user_id) or await asyncio.to_thread(
                readable
            )

        return access, recheck

    # Live-tail only. Clients reconnect via GET /v1/sessions/{id}
    # for snapshot, then open a new stream; events that fire
    # between are deduped client-side by item id (see API.md).
    @router.get(
        "/sessions/{session_id}/stream",
        # response_model=None: returns StreamingResponse, not a model.
        response_model=None,
        # responses=: surface the SSE union to OpenAPI. The
        # ``text/event-stream`` content entry's schema points at the
        # discriminated union so generated clients know what to
        # expect on the wire. ``scripts/dump_openapi.py`` rewrites
        # this in OpenAPI 3.2's ``itemSchema`` form (the OAS 3.2
        # mechanism for typing each item in a sequential stream)
        # before writing ``openapi.json`` to disk.
        responses={
            200: {
                "description": ("SSE stream of :data:`ServerStreamEvent` frames for the session."),
                "content": {
                    "text/event-stream": {
                        "schema": {"$ref": "#/components/schemas/ServerStreamEvent"},
                    },
                },
            },
        },
    )
    async def stream_session(
        request: Request,
        session_id: str,
        idle: bool = False,
    ) -> StreamingResponse:
        """
        Subscribe to the session's live SSE event stream.

        Does NOT replay history; clients reconcile via the snapshot
        endpoint. The generator emits ``[DONE]`` on normal completion
        and uses ``finally`` only for presence cleanup — see
        :func:`_stream_live_events`.

        Holding this stream open registers the caller as a session
        *viewer* (presence): co-viewers' streams receive
        ``session.presence`` events on join/leave/idle edges, and
        this stream's snapshot-on-connect includes the current
        viewer list. Presence is scoped to the session tree's root
        conversation, so viewers of different agents/sub-agents in
        one session see each other. See
        ``omnigent/server/presence.py``.

        :param request: The FastAPI request, used to detect
            disconnect.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param idle: Presence idle flag computed by the web client
            at connect time (tab backgrounded ≥ its debounce). An
            idle *flip* mid-view arrives as a reconnect carrying the
            new value — there is no separate update endpoint.
        :returns: An SSE :class:`StreamingResponse`.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        access, still_readable = await asyncio.to_thread(_open_stream_access, user_id, session_id)
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        runner_client = await _get_runner_client(
            session_id,
            runner_router,
            conversation=conv,
            for_control=True,
        )
        # Hostless children stream on their ancestor's replica too. Reject a
        # routing miss before accepting a stream that would only send heartbeats.
        if runner_client is None and conv.runner_id:
            await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )

        async def _resource_snapshot() -> list[dict[str, Any]]:
            """Gather current resource state to emit as snapshot-on-connect.

            Best-effort: every runner-touching gather is time-boxed and
            guarded so a slow/unavailable runner never blocks the live
            tail. Terminals arrive as ``session.resource.created`` (the
            same shape the web's live handler already consumes); child
            sessions as ``session.child_session.updated``; changed files
            as a single invalidate that triggers a client refetch.

            The in-flight assistant-text replay is NOT read here: it is
            dedup-sensitive and must be captured synchronously at slot
            registration via ``subscribe``'s ``pre_ready_snapshot`` hook,
            before ``ready_event`` suspends. The resource
            gathers below need awaits and are not dedup-sensitive, so they
            stay in this async hook.
            """
            events: list[dict[str, Any]] = []
            try:
                page = await asyncio.to_thread(
                    conversation_store.list_conversations,
                    limit=100,
                    kind="sub_agent",
                    parent_conversation_id=session_id,
                    order="desc",
                    sort_by="created_at",
                )
                visible = await visible_sessions(request, page.data)
                summaries = await _child_session_summaries_from_conversations(
                    visible,
                    session_id,
                    conversation_store,
                )
                for summary in summaries:
                    events.append(
                        {
                            "type": "session.child_session.updated",
                            "conversation_id": session_id,
                            "child_session_id": summary.id,
                            "child": summary.model_dump(mode="json"),
                        }
                    )
            except Exception:
                _logger.debug("snapshot: child sessions failed for %s", session_id, exc_info=True)
            if runner_client is not None:
                try:
                    resp = await asyncio.wait_for(
                        # order=asc: the web cache appends each replayed
                        # ``created`` event, so the replay must arrive in
                        # creation order or the session's own terminal (always
                        # created first) lands behind later agent-launched
                        # ones. limit=1000 (the runner endpoint max) keeps the
                        # oldest-first window from dropping the newest
                        # terminals past the default page of 20.
                        runner_client.get(
                            f"/v1/sessions/{session_id}/resources/terminals",
                            params={"order": "asc", "limit": "1000"},
                        ),
                        timeout=_SNAPSHOT_RUNNER_TIMEOUT_S,
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("data", []):
                            events.append({"type": "session.resource.created", "resource": item})
                except Exception:
                    _logger.debug("snapshot: terminals failed for %s", session_id, exc_info=True)
            # Tell the client to (re)fetch the changed-files list rather
            # than fetching it here (avoids a second runner round-trip).
            events.append(
                {
                    "type": "session.changed_files.invalidated",
                    "session_id": session_id,
                    "environment_id": "default",
                }
            )
            # Current viewer list (full state, includes this stream's own
            # registration) so a joiner never waits for the next presence
            # edge to learn who's here. Scoped to the session tree's root
            # so a sub-agent page sees viewers of every agent in the tree.
            events.append(presence.snapshot(conv.root_conversation_id, session_id))
            return events

        return _SessionStreamResponse(
            _stream_live_events(
                request,
                session_id,
                _resource_snapshot,
                # Presence tracks distinct human actors only — the reserved
                # single-user "local" sentinel maps to None (no tracking),
                # same as message attribution.
                viewer_user_id=_attribution_user(user_id),
                viewer_idle=idle,
                # Scope presence to the tree's root: sub-agent pages open
                # the CHILD conversation's stream, and per-conversation
                # scoping would hide co-viewers on other agents.
                presence_root_id=conv.root_conversation_id,
                viewer_owns_session=lambda: asyncio.to_thread(
                    _is_session_owner,
                    user_id,
                    conv,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
                still_readable=still_readable,
            ),
            media_type="text/event-stream",
            headers={
                "X-Omnigent-Stream-Epoch": inflight_text.stream_epoch(),
                # Keep intermediaries from buffering the SSE stream:
                # ``X-Accel-Buffering: no`` disables nginx-style response
                # buffering so heartbeats and deltas reach the client as
                # they're written (a buffered proxy can delay the 15s
                # heartbeat past a client/idle timeout), and ``no-cache``
                # keeps the long-lived response out of any shared cache.
                # NOTE: this does NOT defeat the Databricks Apps ingress'
                # hard ~5-min HTTP/2 stream-duration cap — that drop is
                # handled by the client's transparent reconnect.
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ── DELETE /sessions/{session_id} ──────────────────────────────

    @router.delete(
        "/sessions/{session_id}",
        response_model=None,
        responses={200: {"model": ConversationDeleted}},
    )
    async def delete_session(
        request: Request,
        session_id: str,
        delete_branch: bool = False,
        capture_logs: bool = False,
    ) -> ConversationDeleted:
        """Delete a session and all associated resources.

        Requires owner-level access. Tears down tasks, runner-side
        resources (environments, terminals), session files, and the
        conversation row.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param delete_branch: Opt-in git cleanup, as a query param
            (``?delete_branch=true``). When ``True`` and the session
            has a server-created worktree (``git_branch`` set), the
            host removes the worktree directory and deletes its branch
            (``git worktree remove --force`` then ``git branch -D``).
            Ignored for sessions with no worktree. If the host
            tunnel is down (typically ``runner_online: false``), the
            delete is rejected with 409 so the caller can retry
            without cleanup rather than receiving a misleading 404.
            A host-reported git failure is still logged and does not
            block the delete. Defaults to ``False`` (worktree and
            branch left untouched). See
            designs/SESSION_GIT_WORKTREE.md.
        :param capture_logs: Opt-in, as a query param
            (``?capture_logs=true``). When ``True`` and the session runs on a
            managed sandbox, the server logs the sandbox's host and runner
            log tails before terminating it, so a client that saw a turn fail
            keeps the evidence. Ignored for sessions without a managed
            sandbox. Defaults to ``False``.
        :returns: A :class:`ConversationDeleted` confirmation.
        :raises OmnigentError: 404 if no session or no access,
            403 if insufficient permissions, 409 if
            ``delete_branch=true`` and the host is offline so
            worktree cleanup cannot run.
        """
        user_id = _require_user(request, auth_provider)
        if permission_store is not None and user_id is not None:
            is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
            if not effective_admin(is_admin):
                grant = await asyncio.to_thread(permission_store.get, user_id, session_id)
                if grant is None or grant.level != LEVEL_OWNER:
                    if grant is not None:
                        raise OmnigentError(
                            "Only the session owner can delete this session",
                            code=ErrorCode.FORBIDDEN,
                        )
                    raise OmnigentError(
                        "Conversation not found",
                        code=ErrorCode.NOT_FOUND,
                    )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if agent_scope_enabled(request):
            await asyncio.to_thread(
                request.app.state.agent_session_scope.require_subtree, request, session_id
            )
        # Capture relay IDs before subtree deletion removes parent links.
        descendant_ids = await _best_effort_stop(session_id, conversation_store, runner_router)
        # Runner-side resource cleanup is best-effort: if the bound
        # runner is offline or unbound, the session must still be
        # deletable. Server-owned records (files and conversation row
        # below) live independently of the runner, and runner-side
        # resources are gone with the runner anyway.
        runner_client: httpx.AsyncClient | None = None
        try:
            runner_client = await _get_runner_client(
                session_id, runner_router, conversation=conv, for_control=True
            )
        except OmnigentError as exc:
            _logger.info(
                "Skipping runner-side cleanup for %s; proceeding with server-side delete: %s",
                session_id,
                exc,
            )
        if runner_client is not None:
            try:
                # Allow initialization, forwarder, and resource cleanup to finish.
                await runner_client.delete(
                    f"/v1/sessions/{session_id}",
                    timeout=60.0,
                )
            except (httpx.HTTPError, ConnectionError):
                _logger.warning(
                    "Runner cleanup failed for %s, falling back",
                    session_id,
                )
        else:
            import contextlib

            from omnigent.runtime import get_terminal_registry

            with contextlib.suppress(RuntimeError):
                await get_terminal_registry().cleanup_conversation(session_id)
        # Opt-in git worktree cleanup: only when delete_branch=true and
        # the session has a server-created worktree. Runs after runner
        # teardown but before the irreversible file cleanup below: an
        # unreachable host fails the delete (409) with the session
        # retained, so nothing irrecoverable may be destroyed first.
        # Git errors on a reachable host stay best-effort.
        if (
            delete_branch
            and conv.git_branch is not None
            and conv.workspace is not None
            and conv.host_id is not None
        ):
            from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY

            await _remove_session_worktree_best_effort(
                host_id=conv.host_id,
                worktree_path=conv.workspace,
                branch=conv.git_branch,
                delete_branch=True,
                host_registry=getattr(request.app.state, "host_registry", None),
                reason="session-delete",
                host_store=getattr(request.app.state, "host_store", None),
                expected_root_fingerprint=conv.labels.get(WORKTREE_ROOT_LABEL_KEY),
                conversation_store=conversation_store,
                exclude_conversation_id=conv.id,
                fail_if_unavailable=True,
            )
        # The subtree delete below also removes every sub-agent, so clean their
        # files too; a blob a fork in another session still shares survives.
        if file_store is not None and artifact_store is not None:
            await _delete_session_tree_files(
                conversation_store, file_store, artifact_store, session_id
            )
        _lift_interrupt_fence(session_id)
        _intentional_stop_sessions.pop(session_id, None)
        deleted = await conversation_store.delete_conversation(session_id)
        if not deleted:
            raise _session_not_found()
        # A relay still inside an offline runner's reconnect grace must not
        # fail the deleted turns when that grace expires.
        _cancel_runner_relays([session_id, *descendant_ids])
        for deleted_id in (session_id, *descendant_ids):
            forget_live_status(deleted_id)
        # The session is gone, so is its launch-progress state. Failed
        # launches are retained in the cache for reload visibility while
        # the session exists; without this eviction every deleted
        # failed-launch session would leak one entry for the process
        # lifetime.
        _session_sandbox_status_cache.pop(session_id, None)
        # Same for MCP startup state: failed/cancelled maps are retained
        # for reload visibility while the session exists, so a session
        # whose MCP startup never settled clean would leak its entry.
        _session_mcp_startup_cache.pop(session_id, None)
        # Same for the extension-pushed model catalog: kept across reloads
        # while the session exists (the extension only pushes on start), so a
        # deleted session would otherwise leak its entry for the process life.
        _pushed_model_options_cache.pop(session_id, None)
        # Drop the deleted session's per-user read-state from every user's
        # caches so they don't accumulate orphan entries for the process
        # lifetime.
        _prune_session_read_state(session_id)
        # Same for the tracker's entry — a deleted session's launch can
        # never be rendezvoused again (access checks 404 first), so a
        # retained failure is dead weight. ``finish`` also settles a
        # still-in-flight entry, releasing any parked message POST into
        # its session re-read (which now correctly 404s); the background
        # task's later ``fail`` on the popped entry is a no-op.
        managed_launches_for_delete = getattr(request.app.state, "managed_launches", None)
        if managed_launches_for_delete is not None:
            managed_launches_for_delete.finish(session_id)
        # Managed-host cleanup: terminate a server-provisioned sandbox and
        # delete its host row (revoking its token) once no other session, such
        # as a /clear continuation, uses it. Best-effort: the provider's
        # lifetime cap reaps stragglers. Laptop hosts are never touched.
        host_store_for_managed = getattr(request.app.state, "host_store", None)
        if conv.host_id is not None and host_store_for_managed is not None:
            from omnigent.server.managed_hosts import release_session_managed_host

            await release_session_managed_host(
                conv.host_id,
                host_store_for_managed,
                getattr(request.app.state, "sandbox_config", None),
                capture_logs=capture_logs,
            )
        try:
            import time as _time

            _srv_id = _get_installation_id()
            _anon_d = _tel_anon_user_id(user_id, _srv_id)
            _usage = conv.session_usage or {}
            _duration: float | None = None
            with contextlib.suppress(Exception):
                _duration = _time.time() - conv.created_at
            _tel_emit(
                _TelSessionDeletedEvent(
                    session_id=session_id,
                    installation_id=_srv_id,
                    anon_user_id=_anon_d,
                    duration_seconds=_duration,
                    input_tokens=_usage.get("input_tokens"),
                    output_tokens=_usage.get("output_tokens"),
                    total_cost_usd=_usage.get("total_cost_usd"),
                )
            )
        except Exception:
            pass
        return ConversationDeleted(id=session_id)
