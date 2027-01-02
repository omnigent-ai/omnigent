"""Runner FastAPI app — spawns harness subprocesses and dispatches to them.

Per ``designs/RUNNER.md`` §1, the runner owns harness subprocesses.
It resolves the harness type + spawn-env from the agent spec (either
via a spec_resolver callback for in-process use, or via
GET /v1/agents/{id}/contents for out-of-process use).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import functools
import itertools
import json
import logging
import math
import os
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    # Type-only import: the runner keeps codex deps out of its runtime import
    # graph (they are imported lazily inside the codex-native helpers).
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.inner.claude_model_access import ClaudeModelAccess
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runner.tool_dispatch import UnknownSessionWorkspace
    from omnigent.terminals.registry import TerminalRegistry

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import TypeAdapter, ValidationError

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.automation_permissions import (
    FACTORY_ROLE_AUTOMATION_HEADER,
    FACTORY_ROLE_AUTOMATION_KEY,
)
from omnigent.debug_logging import (
    debug_event,
    phase_scope,
    runner_primary_session_id,
    set_current_session_id,
)
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.entities.session_resources import (
    DEFAULT_ENVIRONMENT_ID,
    session_resource_view_to_dict,
    terminal_resource_id,
)
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    SUB_AGENT_UNRESOLVED_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
)
from omnigent.harness_aliases import (
    canonicalize_harness,
    hosts_repl_terminal,
    is_native_harness,
)
from omnigent.harness_availability import CODEX_CANONICAL_HARNESSES
from omnigent.harness_capabilities import InstructionDelivery
from omnigent.harness_plugins import (
    harness_capabilities,
    is_parent_owned_subagent_labels,
    load_object,
    model_env_keys,
    spawn_env_builders,
)
from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.inner.native_attachments import framework_context_ids
from omnigent.llms.errors import detect_request_size_overflow
from omnigent.native.failure_telemetry import failure_log_attributes, normalize_failure_context
from omnigent.native.input_diagnostics import input_attributes
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
)
from omnigent.native.permission_modes import (
    GENIE_PERMISSION_MODE_ENV,
    GENIE_UNKNOWN_PERMISSION_MODE,
    PERMISSION_LAUNCH_ARGS,
    genie_session_permission_mode,
)
from omnigent.process_logging import data_dir
from omnigent.runner import native as _native
from omnigent.runner import pending_approvals, pr_reports
from omnigent.runner import subagent_work as _subagent_work
from omnigent.runner.acp_model_options import forget_delivered as forget_acp_model_options
from omnigent.runner.acp_model_options import report_acp_model_options
from omnigent.runner.acp_subagent_sessions import (
    _chain_acp_subagent_post,
    _complete_acp_subagent_child,
    _mint_acp_subagent_child,
    _post_acp_subagent_tool_call,
)
from omnigent.runner.app_support import (
    SpecResolver,
    _client_safe_error_detail,
    _CommentRelayBinding,
    _require_full_native_lock_coverage,
    _resolve_forwarded_message_content,
    _shared_scheduled_run,
    _SpecEntry,
    _TurnMessage,
    _unwrap_spec_entry,
)
from omnigent.runner.background_titles import (
    BackgroundTitleContext,
    BackgroundTitleHarnessError,
    generator_spec_for_harness,
)
from omnigent.runner.background_titles import (
    generate_background_title as run_background_title,
)
from omnigent.runner.background_titles.service import BACKGROUND_TITLE_MAX_PROMPT_CHARS
from omnigent.runner.background_work_reports import BackgroundWorkReporter
from omnigent.runner.bounded_queue import (
    EVENT_QUEUE_CAP,
    bounded_put,
    forget_bounded_queue_drops,
    retire_bounded_queue,
)
from omnigent.runner.chrome_browser import register_chrome_browser_routes
from omnigent.runner.claude_native_mcp_controls import ClaudeNativeMcpControls
from omnigent.runner.codex.goal import CodexGoalRunner
from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR
from omnigent.runner.journal_tools import (
    answer_arrives_as_message,
    cancel_session_questions,
    invalidate_server_features,
    server_orchestrator_skills_enabled,
    server_workflows_enabled,
)
from omnigent.runner.launch_failure import (
    TERMINAL_CLOSED_OUTSIDE_OMNIGENT,
    FailureDiagnosis,
    classify_terminal_failure,
)
from omnigent.runner.live_mcp_routes import register_live_mcp_routes
from omnigent.runner.mcp_execution_registry import (
    McpExecutionRegistry,
)
from omnigent.runner.mcp_routes import register_mcp_routes
from omnigent.runner.model_option_routes import register_model_option_routes
from omnigent.runner.native import (
    _REPL_TERMINAL_NAME,
    _REPL_TERMINAL_SESSION_KEY,
    _SESSION_METADATA_PARAMS,
    NativeLaunchContext,
    PreLaunchResult,
    ResolvedSpec,
    _antigravity_native_terminal_arrives_via_transfer,
    _auto_create_repl_terminal,
    _cancel_auto_forwarder_task,
    _claude_native_bridge_id_for_session,
    _claude_native_bridge_id_with_optional_labels,
    _claude_native_session_wants_rebuild,
    _claude_native_terminal_arrives_via_transfer,
    _codex_native_terminal_arrives_via_transfer,
    _codex_session_needs_runner_terminal,
    _delete_native_bridge_dirs,
    _ensure_orchestrator_skills_in_bundle,
    _forward_harness_response,
    _is_spec_local_native_python_tool,
    _launch_native_terminal,
    _publish_terminal_pending,
    _required_runner_env,
    _resolve_native_spawn_env,
    _resolved_spec_workdir,
    _resolved_workdir_for_spec,
    _rewrap_like,
    _session_labels_for_runner_spawn,
    _session_payload_for_host_spawn_check,
    _unwrap_resolved_spec,
)
from omnigent.runner.native import orchestration as _native_runtime
from omnigent.runner.native.interrupt import NativeInterruptRunner
from omnigent.runner.native_controls import build_native_controls
from omnigent.runner.policy_proxy import _evaluate_policy_via_omnigent
from omnigent.runner.proxy_mcp_manager import McpTurnContext, ProxyMcpManager
from omnigent.runner.resource_registry import (
    SessionResourceRegistry,
    TerminalExitEvent,
    TerminalLifecycle,
    trim_terminal_output,
)
from omnigent.runner.resource_routes import register_resource_routes
from omnigent.runner.session_history import build_session_history, is_cancellation_marker
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    parse_runner_session_init_envelope,
)
from omnigent.runner.session_instructions import (
    claim_instructions_publication,
    claude_sdk_session_instructions,
    deliver_in_claim_order,
    forget_session_instructions,
    latest_session_skills,
    latest_session_update_instructions,
    mark_delivery_unresolved,
    remember_given_instructions,
    remember_pending_instructions,
    remember_sdk_session_instructions,
    remember_session_instructions,
    remember_session_skills,
    session_instructions_update,
)
from omnigent.runner.sign_in_watch import build_sign_in_watch
from omnigent.runner.subagent_recovery import build_subagent_recovery
from omnigent.runner.subagent_routing import (
    PLAIN_SESSION,
    SessionRoutingClass,
    forget_session_routing_class,
    remember_session_routing_class,
    routing_class_from_snapshot,
    session_routing_class,
)
from omnigent.runner.subagent_work import (
    _CODEX_NATIVE_HARNESS,
    _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX,
    _SUBAGENT_TERMINAL_STATUSES,
    _WAKE_POST_MAX_ATTEMPTS,
    WakeOutcome,
    _child_session_parents,
    _ChildParentMeta,
    _deliver_subagent_completion,
    _format_async_result_wake_notice,
    _format_subagent_wake_notice,
    _message_send_holds,
    _post_subagent_wake,
    _session_inboxes_ref,
    _session_status_to_task_status,
    _subagent_delivery_not_confirmed_response,
    _subagent_recovery_done,
    _subagent_recovery_locks,
    _subagent_work_by_child,
    _subagent_work_by_parent,
    _SubagentDeliveryAck,
    _SubagentWorkEntry,
    _truncate_child_preview,
    arm_subagent_child_start_timeout,
    deliver_refused_retry,
    get_subagent_work,
    hold_turn_report,
    latest_wake_eligible_subagent_work,
    list_subagent_work,
    mark_subagent_work_started,
    mark_subagent_work_terminal,
    native_turn_response_id,
    note_message_report_refused,
    note_message_turn_ended,
    note_message_turn_started,
    note_report_taken,
    note_subagent_child_start_reported,
    note_subagent_child_turn_settled,
    refused_retry_needs_own_entry,
    report_taken_by,
    settle_refused_retry,
    stale_message_turn_ack,
    subagent_needs_inbox_wake,
    undrained_refused_retries,
    unregister_child_session,
    unregister_subagent_work_for_session,
    wrapper_label_from_labels,
)
from omnigent.runtime import (
    child_questions_stamp,
    routing_stamp,
    set_remote_child_questions_available,
    set_remote_routing_available,
)
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, NoLiveHarnessError
from omnigent.runtime.host_restart import HostRestartNotices, runner_boot_id
from omnigent.runtime.prompt import (
    GATED_COMPOSED_INSTRUCTION_HARNESSES,
    build_instructions,
    build_instructions_nullable,
    raw_author_instructions,
)
from omnigent.scheduled_context import current_scheduled_run, scheduled_run_scope
from omnigent.server.schemas import (
    BackgroundSessionTitleRequest,
    BackgroundSessionTitleResponse,
    ChildQuestionWake,
    PendingElicitationAnswer,
)
from omnigent.session_event_batch import MAX_SESSION_EVENT_REQUEST_BYTES
from omnigent.spec.skill_sources import resolve_session_skills
from omnigent.spec.types import AgentSpec, LocalToolInfo, SkillSpec
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)
from omnigent.util.dedicated_executor import DedicatedExecutor
from omnigent.util.http_retry import clearly_unaccepted, retry_unaccepted
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)
_CATCH_UP_ACCEPTED_RERUNS = itertools.count(1)
_BRIDGE_NOTIFICATIONS = DedicatedExecutor(max_workers=2, thread_name_prefix="runner-bridge-notify")

# Allow process termination and forwarder cleanup to finish before DELETE proceeds.
_SESSION_INIT_CANCEL_TIMEOUT_S = 20.0


# Pending questions outlive prompt delivery; poll outside the turn watchdog.
_CLAUDE_PENDING_PROMPT_POLL_S = 0.5
# How often a pending agent-requested compaction rechecks settlement.
_SESSION_COMPACT_POLL_INTERVAL_S = 0.25
# How long graceful shutdown waits for compaction controls being dispatched.
_SESSION_COMPACT_WITHDRAW_TIMEOUT_S = 5.0

# How long a message refused by a launcher sign-in may wait, including the time the server
# already had it queued. Must stay inside the server's pending-input lifetime, so a refusal
# that outlasts the wait is still recorded and shown.
_SIGN_IN_HOLD_MAX_S = 8 * 60.0
# Refusals one sign-in wait absorbs; a pane that keeps asking after it looked ready fails.
_SIGN_IN_HOLD_MAX_REPEATS = 3


@dataclasses.dataclass
class _SignInHold:
    """
    One session's wait for a launcher sign-in that refused its queued message.

    :param deadline: ``time.monotonic()`` at which the wait gives up.
    :param holds: Refusals absorbed so far.
    :param waiting: Whether the queue is paused until the sign-in completes.
    :param releasing: Whether the sign-in watcher saw the agent ready and is
        announcing the resend; until it resumes the queue, the deadline can't.
    :param resent: Whether the wait ran out and its message is being resent, so
        a watcher that sees the agent ready meanwhile asks for no resend.
    """

    deadline: float
    holds: int = 0
    waiting: bool = False
    releasing: bool = False
    resent: bool = False


def _sign_in_hold_deadline(body: Mapping[str, Any]) -> float:
    """
    Return when a sign-in wait for the refused message *body* gives up.

    The wait gets :data:`_SIGN_IN_HOLD_MAX_S`, less the time the server says the
    message was already queued, e.g. behind a slow start.

    :param body: The refused message, carrying the server's ``input_enqueued_at_ms``
        when the server sent one.
    :returns: A ``time.monotonic()`` deadline, in the past when no time is left.
    """
    enqueued_at_ms = input_attributes(body).get("input_enqueued_at_ms")
    queued_s = 0.0
    if isinstance(enqueued_at_ms, int):
        queued_s = max(0.0, time.time() - enqueued_at_ms / 1000)
    return time.monotonic() + _SIGN_IN_HOLD_MAX_S - queued_s


_SPEC_FETCH_HTTP_STATUS = re.compile(r"failed with HTTP (\d{3})$")


def _spec_resolve_error_detail(exc: BaseException) -> str:
    """Name a failed agent-spec load's structured cause in the client detail.

    Only the exception type, its direct cause's type, the server's HTTP status
    and a credential failure's user-facing remedy appear; other free-form text
    stays in the runner log. A rate limit gets a plain message of its own.

    :param exc: The spec resolver failure, e.g. ``httpx.ConnectError(...)`` or
        ``RuntimeError("spec_resolver: GET /v1/... failed with HTTP 503")``.
    :returns: e.g. ``"Could not load the agent spec (ConnectError). Request
        failed on the runner; see the runner log for details: ~/..."``.
    """
    cause = _native_runtime._native_terminal_start_failure_cause(exc)
    status = _SPEC_FETCH_HTTP_STATUS.search(str(exc)) if isinstance(exc, RuntimeError) else None
    if status is not None:
        cause = f"{cause} HTTP {status.group(1)}"
    detail = _client_safe_error_detail(exc, context="spec resolve")
    if status is not None and status.group(1) == "429":
        # The fetch already waited the limit out as long as it could.
        return "Could not load the agent spec: rate limited by the server. Try again in a minute."
    auth_error = next(
        (error for error in (exc, exc.__cause__) if isinstance(error, DatabricksAuthError)), None
    )
    if auth_error is not None:
        detail = _with_credential_remedy(auth_error, detail)
    return f"Could not load the agent spec ({cause}). {detail}"


def _with_credential_remedy(error: DatabricksAuthError, detail: str) -> str:
    """Prefix a client detail with a credential failure's message, written for the user.

    :param error: e.g. ``DatabricksAuthError("... Run: databricks auth login -p dev")``.
    :param detail: Client-safe detail from :func:`_client_safe_error_detail`.
    :returns: e.g. ``"... Run: databricks auth login -p dev. Request failed on the runner; ..."``.
    """
    return f"{str(error).rstrip('.')}. {detail}"


def _sub_agent_unresolved_error(
    session_id: str | None, sub_agent_name: str, parent_entry: object
) -> OmnigentError:
    """
    Build the failure for a sub-agent name the parent spec does not declare.

    Running such a child on the parent's spec would hand it the parent's
    prompt, tools and harness and let it report success as the wrong agent,
    e.g. after the sub-agent was renamed or removed from the bundle.

    :param session_id: The child session being resolved.
    :param sub_agent_name: The undeclared name, e.g. ``"renamed_worker"``.
    :param parent_entry: The resolved parent spec entry that was searched.
    :returns: A ``SUB_AGENT_UNRESOLVED`` error naming both specs.
    """
    parent_spec = _unwrap_resolved_spec(parent_entry)
    parent_name = parent_spec.name if parent_spec is not None else None
    _logger.warning(
        "Sub-agent %r for session %s is not declared in parent spec %r; "
        "refusing to run it on the parent spec.",
        sub_agent_name,
        session_id,
        parent_name,
        extra={"session_id": session_id},
    )
    return OmnigentError(
        f"Sub-agent {sub_agent_name!r} is not declared in its parent agent "
        f"{parent_name!r}: it was renamed, removed or never declared. Restore "
        "its definition or dispatch a declared sub-agent.",
        code=ErrorCode.SUB_AGENT_UNRESOLVED,
    )


class _SubAgentMetadataUnavailableError(OmnigentError):
    """A sub-agent lookup missed, but the session metadata that decides it is unreadable.

    Retryable: the session may be a native transcript mirror whose labels
    could not be read, so it is neither refused nor run.
    """

    def __init__(self, session_id: str, sub_agent_name: str, status_code: int | None) -> None:
        super().__init__(
            f"Could not read session {session_id!r} metadata to check its sub-agent "
            f"{sub_agent_name!r} (HTTP {status_code}); retry.",
            code=ErrorCode.INTERNAL_ERROR,
        )

    @property
    def http_status(self) -> int:
        """503, so every route reports the failure as retryable."""
        return 503


class _SubAgentScopedSpecCache(dict[str, Any]):
    """A per-session spec cache that never serves another sub-agent's spec.

    Every reader goes through ``get``, ``[]`` or ``in``. Once a session names
    a sub-agent, an entry not selected for that name, e.g. a parent cached
    during a metadata outage, is evicted rather than returned. The check is
    in memory only.
    """

    def __init__(
        self,
        sub_agent_name: Callable[[str], str | None],
        selected_for: Callable[[str, object, str], bool],
        evict: Callable[[str], None],
    ) -> None:
        """
        :param sub_agent_name: The name a session currently carries, if any.
        :param selected_for: Whether an entry was selected for that name.
        :param evict: Drops a session's cached specs and what derives from them.
        """
        super().__init__()
        self._sub_agent_name = sub_agent_name
        self._selected_for = selected_for
        self._evict = evict

    def _serves(self, session_id: str) -> bool:
        if not dict.__contains__(self, session_id):
            return False
        name = self._sub_agent_name(session_id)
        entry = dict.__getitem__(self, session_id)
        if not name or entry is None or self._selected_for(session_id, entry, name):
            return True
        self._evict(session_id)
        return False

    def drop_if_stale(self, session_id: str) -> None:
        """Evict the session's entry now if it was selected for another sub-agent."""
        self._serves(session_id)

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        return dict.__getitem__(self, key) if self._serves(key) else default

    def __getitem__(self, key: str) -> Any:
        if not self._serves(key):
            raise KeyError(key)
        return dict.__getitem__(self, key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self._serves(key)


def _refusal_checked_spec_resolver(
    fetch: SpecResolver,
    refusals: Mapping[str, object],
    reuse: Callable[[str], Awaitable[None]],
) -> SpecResolver:
    """
    Check a session's remembered sub-agent refusal before fetching its bundle.

    :param fetch: The resolver that downloads and extracts the agent bundle.
    :param refusals: Sessions already refused, keyed by session id.
    :param reuse: Re-raises a remembered refusal, or retires it and returns.
    :returns: A resolver with the same signature as *fetch*.
    """

    async def resolve(agent_id: str, session_id: str | None = None) -> _SpecEntry | None:
        if session_id is not None and session_id in refusals:
            await reuse(session_id)
        return await fetch(agent_id, session_id)

    return resolve


@dataclasses.dataclass(frozen=True)
class _SubAgentRefusal:
    """A session already refused as ``SUB_AGENT_UNRESOLVED``, reused until invalidated.

    Holds the message, not the exception: re-raising one stored exception
    would grow its traceback, and pin each request's frames, on every reuse.

    :param sub_agent_name: The undeclared name, e.g. ``"renamed_worker"``.
    :param agent_id: The parent agent searched, e.g. ``"ag_parent"``.
    :param agent_revision: The agent revision the refusal was decided on, if
        known; a request carrying another revision decides again.
    :param message: The refusal's client-facing message.
    """

    sub_agent_name: str
    agent_id: str | None
    agent_revision: str | None
    message: str

    def error(self) -> OmnigentError:
        """Build a fresh refusal to raise for one request."""
        return OmnigentError(self.message, code=ErrorCode.SUB_AGENT_UNRESOLVED)


def __getattr__(name: str) -> object:
    """Preserve private native-helper imports during the package move."""
    return cast(object, getattr(_native, name))


class _NativeBuilderCall(Protocol):
    async def __call__(self, *args: object, **kwargs: object) -> object: ...


def _native_builder(name: str) -> _NativeBuilderCall:
    async def _call(*args: object, **kwargs: object) -> object:
        overrides: list[tuple[str, object]] = []
        for dependency in _native.__all__:
            if not dependency.startswith("_auto_create_") and dependency in globals():
                app_value = globals()[dependency]
                runtime_value = getattr(_native_runtime, dependency)
                if app_value is not runtime_value:
                    overrides.append((dependency, runtime_value))
                    setattr(_native_runtime, dependency, app_value)
        try:
            builder = cast(_NativeBuilderCall, getattr(_native_runtime, name))
            return await builder(*args, **kwargs)
        finally:
            for dependency, runtime_value in reversed(overrides):
                setattr(_native_runtime, dependency, runtime_value)

    return _call


for _builder_name in (
    "_auto_create_antigravity_terminal",
    "_auto_create_claude_terminal",
    "_auto_create_codex_terminal",
    "_auto_create_cursor_terminal",
    "_auto_create_devin_terminal",
    "_auto_create_goose_terminal",
    "_auto_create_hermes_terminal",
    "_auto_create_kimi_terminal",
    "_auto_create_kiro_terminal",
    "_auto_create_opencode_terminal",
    "_auto_create_pi_terminal",
    "_auto_create_qwen_terminal",
    "_auto_create_repl_terminal",
):
    globals()[_builder_name] = _native_builder(_builder_name)


# Servers before 0.3.0 cannot serialize the runner's "waiting" status.
# Unknown versions also downgrade to "running" so old servers never return 500.
_WAITING_STATUS_MIN_SERVER_VERSION = "0.3.0"
# Published statuses that mean a session's terminal is still working a turn.
# ``waiting`` is parked on background work or sub-agents, so it keeps the
# runner alive too. A ``running`` turn parked on a dialog is a human wait
# instead, bounded by ``_resolve_human_wait_hold_s``.
_IN_FLIGHT_SESSION_STATUSES = ("running", "waiting")
_HUMAN_WAIT_HOLD_ENV = "OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S"
# One day, matching the default ASK wait in ``pending_approvals``: a human gate
# should outlive a user stepping away without pinning the runner forever.
_DEFAULT_HUMAN_WAIT_HOLD_S = 24 * 60 * 60.0


def _resolve_human_wait_hold_s() -> float:
    """Resolve how long a session parked on a human holds the idle watchdog open.

    Honors :envvar:`OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S` (``0`` keeps the hold
    unbounded); otherwise one day. An unparseable, negative or non-finite value
    logs a warning and falls back to the default so an env typo cannot fail
    runner boot or silently disable the hold.

    :returns: Hold in seconds, e.g. ``86400.0``; ``0.0`` means unbounded.
    """
    raw = os.environ.get(_HUMAN_WAIT_HOLD_ENV)
    if not raw:
        return _DEFAULT_HUMAN_WAIT_HOLD_S
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        _logger.warning(
            "%s=%r is not a finite non-negative number; using default %ss",
            _HUMAN_WAIT_HOLD_ENV,
            raw,
            _DEFAULT_HUMAN_WAIT_HOLD_S,
        )
        return _DEFAULT_HUMAN_WAIT_HOLD_S
    return value


_PROMPT_WAIT_EXPIRED_MESSAGE = (
    "The terminal prompt this message was waiting behind went unanswered, so "
    "Omnigent stopped waiting and the message was not sent. Answer the prompt in "
    "the terminal, then send the message again."
)


def _prompt_wait_expired_failure(body: Mapping[str, Any]) -> _JsonObject:
    """
    Build the failure for one message queued behind a prompt that went unanswered.

    It names the message, not the session's turn: ``input_only`` with its own
    response id, so the server records it without ending a turn still parked
    on the prompt. It carries the message content, within the session event
    request limit, because the server's queued copy may have expired by then.

    :param body: The queued message body, e.g. ``{"type": "message", "content": [...]}``.
    :returns: A ``response.failed`` event.
    """
    payload = _response_failed_payload(
        {
            "code": "native_prompt_wait_expired",
            "message": _PROMPT_WAIT_EXPIRED_MESSAGE,
            "undelivered": True,
        },
        input_identity=_input_identity(body),
    )
    payload["input_only"] = True
    cast(_JsonObject, payload["response"])["id"] = f"resp_{uuid.uuid4().hex}"
    content = body.get("content")
    if isinstance(content, list) and content:
        try:
            # UTF-8 bytes, as the server's request limit counts them.
            encoded = json.dumps(content, separators=(",", ":"), ensure_ascii=False).encode()
        except (TypeError, ValueError):
            encoded = None
        if encoded is not None and len(encoded) <= MAX_SESSION_EVENT_REQUEST_BYTES:
            payload["input_content"] = content
    return payload


def _on_event_loop() -> bool:
    """Return whether the caller runs on an event loop rather than a plain thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


# Cached server version from the /api/version probe; ``None`` until a probe
# succeeds. A failed probe stays ``None`` and is retried on the next
# session-create — the GET is cheap and self-heals a transient failure.
_server_version: str | None = None
# Whether the server on the current connection said, in an init envelope or a
# session stream request, that it accepts pane-inferred status edges. A
# reconnect clears it.
_server_accepts_inferred_status = False
# Whether the current server supports input-only settlement; cleared on reconnect.
_server_accepts_input_only_failures = False
# Queued on a session's event stream to make an open stream deliver its held
# input-only reports; never sent.
_INPUT_REPORTS_READY: dict[str, object] = {"type": "runner.input_reports_ready"}


def _acknowledge_settings_rollback(response: Response) -> JSONResponse:
    """Mark a refused Codex settings response as not kept by this runner."""
    try:
        content = json.loads(bytes(response.body))
    except ValueError:
        content = None
    if not isinstance(content, dict):
        content = {}
    return JSONResponse(
        status_code=response.status_code, content={**content, "rollback_on_refusal": True}
    )


def _invalid_effort_response(effort: object) -> JSONResponse | None:
    """Return the 400 for a non-string, non-null session-event effort, else ``None``."""
    if effort is None or isinstance(effort, str):
        return None
    return JSONResponse(
        status_code=400,
        content={"error": "invalid_input", "detail": "Body 'effort' must be a string or null"},
    )


def _version_supports_waiting_status(server_version: str) -> bool:
    """
    Whether *server_version* can serialize ``session.status: "waiting"``.

    :param server_version: The server's reported version, e.g. ``"0.2.0"`` or
        ``"0.3.0.dev0"``.
    :returns: ``True`` iff the server's PEP 440 release tuple is ``>= 0.3.0``
        (the release that added "waiting" to the session-status model).
    """
    from packaging.version import InvalidVersion, Version

    try:
        return (
            Version(server_version).release >= Version(_WAITING_STATUS_MIN_SERVER_VERSION).release
        )
    except InvalidVersion:
        _logger.warning(
            "server version %r is not PEP 440; treating waiting status support as unknown",
            server_version,
            extra={"session_id": runner_primary_session_id()},
        )
        return False


# A failed relay start leaves tool_relay.json naming the previous session, and
# ensure_comment_relay logs such a failure instead of raising, so a transferred
# Claude session retries until its relay advertises it.
_CLAUDE_TRANSFER_RELAY_ATTEMPTS = 3
_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S = 2.0


def _bridge_names_other_session(bridge_dir: Path, owner_session_ids: frozenset[str]) -> bool:
    """
    Return whether the bridge's active session is outside the expected owners.

    :param bridge_dir: Bridge directory path, e.g. ``Path("/tmp/omnigent/x")``.
    :param owner_session_ids: Sessions the bridge may name, e.g.
        ``frozenset({"conv_new", "conv_old"})``.
    :returns: ``True`` when ``bridge.json`` names a session outside
        ``owner_session_ids``; ``False`` when it names one of them or none.
    """
    from omnigent.harnesses.claude_native.bridge import read_active_session_id

    active = read_active_session_id(bridge_dir)
    return active is not None and active not in owner_session_ids


async def _start_claude_relay_for_inbound_transfer(
    session_id: str,
    *,
    server_client: httpx.AsyncClient | None,
    session_labels: Mapping[str, str] | None,
    ensure_comment_relay: Callable[..., Awaitable[None]],
) -> None:
    """
    Start the tool relay of a Claude session whose terminal transfers in.

    A ``/clear`` or ``/fork`` rotation hands the live terminal to the new
    session, so until a relay for it is advertised, ``tool_relay.json`` names
    the previous session's relay and the bridge's tool calls fail.

    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` without ``session_labels`` leaves the bridge unknown, so no
        relay starts.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None`` selects the labels callback.
    :param ensure_comment_relay: The runner's relay starter.
    :returns: None.
    """
    from omnigent.harnesses.claude_native.bridge import (
        BRIDGE_ID_LABEL_KEY,
        bridge_dir_for_bridge_id,
        read_active_session_id,
        tool_relay_session_id,
    )

    labels = session_labels
    if labels is None:
        if server_client is None:
            return
        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )
    bridge_dir = bridge_dir_for_bridge_id(labels.get(BRIDGE_ID_LABEL_KEY) or session_id)
    _logger.info(
        "Starting the Claude tool relay for a session whose terminal transfers in: session=%s",
        session_id,
        extra={"session_id": session_id},
    )
    # The rotation binds this session before it moves the bridge to it, so the bridge
    # can still name the previous session here. Only a session other than these two
    # means a later transfer took the bridge.
    owner_session_ids = frozenset(
        sid for sid in (session_id, read_active_session_id(bridge_dir)) if sid is not None
    )
    for attempt in range(1, _CLAUDE_TRANSFER_RELAY_ATTEMPTS + 1):
        # A later transfer can take the bridge while this start waits; stop rather than
        # replace the newer session's advertisement.
        if _bridge_names_other_session(bridge_dir, owner_session_ids):
            _logger.info(
                "Claude tool relay start for a transferred session superseded: session=%s",
                session_id,
                extra={"session_id": session_id},
            )
            return
        try:
            await ensure_comment_relay(
                session_id,
                explicit_bridge_dir=bridge_dir,
                await_notify=False,
                bridge_owner_session_ids=owner_session_ids,
            )
        except Exception:
            # A start can still raise, e.g. when the agent spec is fetched again
            # and the fetch fails; that attempt counts and the next one retries.
            # Cancellation is not an Exception and still propagates.
            _logger.warning(
                "Claude tool relay start for a transferred session failed: session=%s attempt=%d",
                session_id,
                attempt,
                exc_info=True,
                extra={"session_id": session_id},
            )
        if tool_relay_session_id(bridge_dir) == session_id:
            return
        if attempt < _CLAUDE_TRANSFER_RELAY_ATTEMPTS:
            await asyncio.sleep(_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S)
    _logger.warning(
        "Claude tool relay for a transferred session not advertised after %d attempts: session=%s",
        _CLAUDE_TRANSFER_RELAY_ATTEMPTS,
        session_id,
        extra={"session_id": session_id},
    )


async def _start_codex_relay_for_inbound_transfer(
    session_id: str,
    *,
    server_client: httpx.AsyncClient | None,
    session_labels: Mapping[str, str] | None,
    ensure_comment_relay: Callable[..., Awaitable[None]],
) -> None:
    """
    Start the tool relay of a Codex session whose terminal transfers in.

    Such a session skips auto-create, which is what starts the relay. The
    bridge then advertises the previous session's relay, which policy hooks
    refuse, so every hook pays the direct route until a web turn arrives.

    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` without ``session_labels`` leaves the bridge unknown, so no
        relay starts.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None`` selects the labels callback.
    :param ensure_comment_relay: The runner's relay starter.
    :returns: None.
    """
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id as codex_bridge_dir_for_bridge_id,
    )

    labels = session_labels
    if labels is None:
        if server_client is None:
            return
        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )
    bridge_dir = codex_bridge_dir_for_bridge_id(
        labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY) or session_id
    )
    _logger.info(
        "Starting the Codex tool relay for a session whose terminal transfers in: session=%s",
        session_id,
        extra={"session_id": session_id},
    )
    await ensure_comment_relay(session_id, explicit_bridge_dir=bridge_dir, await_notify=False)


# The reader binds the new session, then transfers the terminal and writes bridge
# state. Its client gives each request 30 s per phase and gives up the rotation
# on a timeout, so past this window the transfer can no longer commit.
_ANTIGRAVITY_TRANSFER_COMMIT_TIMEOUT_S = 300.0
_ANTIGRAVITY_TRANSFER_COMMIT_POLL_S = 0.25
_ANTIGRAVITY_TRANSFER_COMMIT_MAX_POLL_S = 5.0


async def _antigravity_transfer_committed(
    session_id: str,
    bridge_dir: Path,
    terminal_registry: TerminalRegistry,
    *,
    timeout_s: float,
    poll_s: float,
) -> bool:
    """
    Wait until the agy terminal and the bridge state both name *session_id*.

    The runner's own terminal registry shows the transfer; ``state.json``, which
    the reader writes after it, shows that the reader rebound.

    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param bridge_dir: The shared antigravity bridge directory.
    :param terminal_registry: The runner's terminal registry.
    :param timeout_s: Seconds to wait before giving up.
    :param poll_s: Seconds before the second check; the gap then doubles up
        to :data:`_ANTIGRAVITY_TRANSFER_COMMIT_MAX_POLL_S`.
    :returns: ``True`` once both name the session; ``False`` on timeout.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        if terminal_registry.get(session_id, "antigravity", "main") is not None:
            state = antigravity_native_bridge.read_bridge_state(bridge_dir)
            if state is not None and state.session_id == session_id:
                return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(poll_s, remaining))
        poll_s = min(poll_s * 2, _ANTIGRAVITY_TRANSFER_COMMIT_MAX_POLL_S)


async def _start_antigravity_relay_for_inbound_transfer(
    session_id: str,
    *,
    server_client: httpx.AsyncClient | None,
    session_labels: Mapping[str, str] | None,
    ensure_comment_relay: Callable[..., Awaitable[None]],
    terminal_registry: TerminalRegistry,
    commit_timeout_s: float = _ANTIGRAVITY_TRANSFER_COMMIT_TIMEOUT_S,
    commit_poll_s: float = _ANTIGRAVITY_TRANSFER_COMMIT_POLL_S,
    relay_retry_backoff_s: float = _CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S,
) -> None:
    """
    Start the tool relay of an antigravity-native session whose terminal transfers in.

    Such a session skips auto-create, which is what starts the relay. The shared
    bridge dir then keeps advertising the previous session's relay, which
    refuses the new session's calls. The runner binds the new session before
    the reader transfers the terminal, and a failed transfer leaves the reader
    on the previous session, so the relay is published only once the transfer
    has committed; until then the previous advertisement stays.

    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` without ``session_labels`` leaves the bridge unknown, so no
        relay starts.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None``, or labels without the bridge id, select the labels callback.
    :param ensure_comment_relay: The runner's relay starter.
    :param terminal_registry: The runner's terminal registry, which shows the transfer.
    :param commit_timeout_s: Seconds to wait for the transfer to commit.
    :param commit_poll_s: Seconds before the second commit check.
    :param relay_retry_backoff_s: Seconds between relay start attempts.
    :returns: None.
    """
    from omnigent.harnesses.claude_native.bridge import tool_relay_session_id

    label_key = antigravity_native_bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY
    labels = session_labels
    # The inbound check derived the bridge from the server's labels, so an
    # envelope without the bridge id must not fall back to the session id.
    if (labels is None or not labels.get(label_key)) and server_client is not None:
        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )
    if labels is None:
        return
    bridge_dir = antigravity_native_bridge.bridge_dir_for_bridge_id(
        labels.get(label_key) or session_id
    )
    if not await _antigravity_transfer_committed(
        session_id,
        bridge_dir,
        terminal_registry,
        timeout_s=commit_timeout_s,
        poll_s=commit_poll_s,
    ):
        _logger.warning(
            "Antigravity terminal transfer did not commit; keeping the previous relay: session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return
    antigravity_native_bridge.write_mcp_bridge_config(bridge_dir)
    _logger.info(
        "Starting the antigravity tool relay for a session whose terminal transfers in: "
        "session=%s",
        session_id,
        extra={"session_id": session_id},
    )
    # ensure_comment_relay logs a failed start instead of raising, so retry
    # until the relay advertises the session, as the Claude transfer does.
    for attempt in range(1, _CLAUDE_TRANSFER_RELAY_ATTEMPTS + 1):
        await ensure_comment_relay(session_id, explicit_bridge_dir=bridge_dir, await_notify=False)
        if tool_relay_session_id(bridge_dir) == session_id:
            return
        if attempt < _CLAUDE_TRANSFER_RELAY_ATTEMPTS:
            await asyncio.sleep(relay_retry_backoff_s)
    _logger.warning(
        "Antigravity tool relay for a transferred session not advertised after %d attempts: "
        "session=%s",
        _CLAUDE_TRANSFER_RELAY_ATTEMPTS,
        session_id,
        extra={"session_id": session_id},
    )


def _schedule_antigravity_relay_for_inbound_transfer(
    session_id: str,
    *,
    server_client: httpx.AsyncClient | None,
    session_labels: Mapping[str, str] | None,
    ensure_comment_relay: Callable[..., Awaitable[None]],
    terminal_registry: TerminalRegistry | None,
    background_tasks: set[asyncio.Task[Any]],
) -> asyncio.Task[None] | None:
    """
    Start :func:`_start_antigravity_relay_for_inbound_transfer` in the background.

    In the background, as the codex and Claude relays are, so session init does
    not wait for the transfer.

    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param server_client: Omnigent client to resolve the bridge id label.
    :param session_labels: Labels supplied by the initialization envelope.
    :param ensure_comment_relay: The runner's relay starter.
    :param terminal_registry: The runner's terminal registry.
    :param background_tasks: The runner's set of tasks to keep alive.
    :returns: The task, or ``None`` when the runner has no terminal registry to
        show the transfer.
    """
    if terminal_registry is None:
        return None

    async def _start() -> None:
        try:
            await _start_antigravity_relay_for_inbound_transfer(
                session_id,
                server_client=server_client,
                session_labels=session_labels,
                ensure_comment_relay=ensure_comment_relay,
                terminal_registry=terminal_registry,
            )
        except Exception:
            _logger.exception(
                "Failed to start the comment relay for transferred session %s",
                session_id,
                extra={"session_id": session_id},
            )

    with scheduled_run_scope(None, session_id=session_id):
        task = asyncio.create_task(_start(), name=f"antigravity-comment-relay:{session_id}")
    task.add_done_callback(background_tasks.discard)
    background_tasks.add(task)
    return task


async def _get_server_version(server_client: httpx.AsyncClient) -> str | None:
    """
    Resolve the server's version via a one-time ``GET /api/version`` probe.

    Memoized once it succeeds: later calls return the cached version. A failed
    probe returns ``None`` and is retried on the next call, so callers fail safe
    (treat an unknown version as not supporting newer behavior).

    :param server_client: The runner's httpx client pointed at the server.
    :returns: The server's reported version (e.g. ``"0.2.0"``), or ``None`` when
        the probe has not yet succeeded.
    """
    global _server_version
    if _server_version is not None:
        return _server_version
    try:
        resp = await server_client.get("/api/version")
        resp.raise_for_status()
        _server_version = resp.json()["version"]
        _logger.info(
            "resolved server version: %s",
            _server_version,
            extra={"session_id": runner_primary_session_id()},
        )
    except Exception as exc:  # noqa: BLE001 — degrade gracefully; never 500 an old server
        _logger.warning(
            "could not probe server /api/version (%s); treating as unknown",
            exc,
            extra={"session_id": runner_primary_session_id()},
        )
    return _server_version


_NO_BODY_STATUS_CODES = {204, 304}
# Native agents whose forwarder stamps ``turn_completed`` on the idle edges of
# genuinely finished turns (claude: the ``Stop`` hook, which never fires on an
# interrupt). For these, a bare quiescence ``idle`` is NOT a completion. Add a
# key here only together with its forwarder's ``turn_completed`` plumbing,
# or that harness's sub-agent completions stop reaching parent inboxes.
_TURN_OUTCOME_CONFIRMING_NATIVE_AGENTS = frozenset({"claude", "pi"})


# Not in the retryable-harness-error allowlist — desync is terminal, not transient.
_RUNNER_TURN_CONTEXT_DESYNC_CODE = "runner_turn_context_desync"
# Delays before each stranded-wake re-attempt round after a tunnel reconnect.
# The reconnect callback fires BEFORE the new tunnel connection is established,
# and the server 503s an injected parent event while the parent's runner is
# still offline — so pace the rounds to outlast a slow handshake instead of
# spending the bounded per-POST retries against a not-yet-open tunnel. The
# final long round covers a server that is reachable but slow to become ready;
# rounds cost nothing once no parent is stranded (the loop exits early).
_STRANDED_WAKE_RETRY_DELAYS_S = (2.0, 5.0, 10.0, 30.0)

# Cadence for ``session.heartbeat`` keepalive events on the runner's
# ``GET /v1/sessions/{id}/stream`` endpoint. Between turns the event
# queue is idle — without periodic bytes, an intermediate proxy (e.g.
# the Databricks Apps ingress) can drop the long-lived HTTP connection.
# Matches the AP-side ``_SESSION_STREAM_HEARTBEAT_INTERVAL_S``.
_SESSION_STREAM_HEARTBEAT_S = 15.0

# How long a required-terminal exit waits for the session's in-flight turn
# stream to converge before releasing the harness subprocess. The harness
# usually reports the failure that killed its pane (e.g. a prompt-readiness
# timeout) on that very stream; releasing at once would close the client the
# runner is reading and turn the report into a bare transport error. A pane
# that died on its own leaves the harness parked on a readiness wait, so the
# wait is bounded and the stream failure is then attributed to the exit.
_TERMINAL_EXIT_RELEASE_GRACE_S = 2.0
# A pane Omnigent closed itself (a delivery timeout) has its turn's own error
# on the way; releasing the harness before it lands severs the stream carrying
# it, so the wait is longer. The pane is already gone, so nothing else waits.
_EXPECTED_CLOSE_RELEASE_GRACE_S = 15.0
# How long an interrupted in-process turn may take to relay its own terminal,
# which carries its usage, before the cancel floor; within the server's 5s stop deadline.
_INTERRUPTED_TURN_SETTLE_GRACE_S = 1.0
# Display names for the terminals whose exits the runner describes to people.
_TERMINAL_DISPLAY_NAMES = {"claude": "Claude Code"}

# Banner printed by Claude Code on a voluntary /exit or /quit (exit 0).
# The pane activity from printing it can flip the idle memo back to "running"
# before the pane dies, making session_was_idle False on a user-initiated quit.
_CLAUDE_VOLUNTARY_EXIT_MARKER = "Resume this session with:"


# Marker the runner stamps on action_required SSE events it intends
# to dispatch locally. See designs/RUNNER_MCP.md §Explicit dispatch
# marker.
_RUNNER_DISPATCHED_FIELD = "omnigent_runner_dispatched"


def _encode_sse_event(event: Mapping[str, object]) -> bytes:
    """Re-encode an SSE event as a single ``data:`` frame."""
    import json as _json

    return f"data: {_json.dumps(event)}\n\n".encode()


_INPUT_LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "response.in_progress",
        "response.completed",
        "response.failed",
        "response.cancelled",
        "response.incomplete",
    }
)


def _input_identity(source: Mapping[str, object]) -> dict[str, str | int]:
    """Return validated client and server input IDs from a runner or harness body."""
    return input_attributes(
        {**source, "input_stable_id": source.get("input_stable_id") or source.get("stable_id")}
    )


def _response_body_preview(resp: object, *, limit: int = 500) -> str:
    """
    Return a short response-body preview for diagnostics.

    Some runner tests use lightweight response fakes that expose
    ``content`` and ``status_code`` but not HTTPX's convenience
    ``text`` property. Logging should not make those fakes diverge from
    production behavior.

    :param resp: Response-like object, e.g. ``httpx.Response``.
    :param limit: Maximum number of characters to include.
    :returns: Decoded response text preview.
    """
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text[:limit]
    content = getattr(resp, "content", b"")
    if isinstance(content, bytes):
        return content[:limit].decode("utf-8", errors="replace")
    if isinstance(content, str):
        return content[:limit]
    return ""


@dataclasses.dataclass
@dataclasses.dataclass(frozen=True)
class _SessionSnapshot:
    """One ``GET /v1/sessions/{id}`` projected for all runner readers.

    The single source registration, workspace resolution, and spec
    resolution share instead of each fetching. See
    :func:`_session_snapshot` for the single-flight loader.

    :param ok: ``True`` only when the fetch returned HTTP 200.
    :param status_code: The fetch's HTTP status, or ``None`` on a
        transport error before any response, e.g. ``200`` / ``404``.
    :param created_at: Server creation time (UNIX seconds), or the
        runner's wall clock when the fetch failed / omitted it.
    :param workspace: Server-stored workspace path, or ``None``.
    :param agent_id: Bound agent id, or ``None`` when not yet bound /
        the fetch failed, e.g. ``"ag_abc123"``.
    :param sub_agent_name: For sub-agent sessions, the dispatched
        sub-agent's name, e.g. ``"claude_code"`` — used to swap the
        parent spec to the child's sub-spec so the child's harness
        (e.g. ``claude-native``) is resolved instead of the parent's.
        ``None`` for top-level sessions. Projected from the server
        snapshot so the identity survives a runner reconnect / spec-cache
        eviction (the in-memory ``_session_sub_agent_names`` map does not).
    :param parent_session_id: For sub-agent sessions, the parent
        conversation's id, e.g. ``"conv_parent987"``. ``None`` for
        top-level sessions. Lets ``_ensure_subagent_work_entry`` rebuild a lost
        work entry when the in-memory map was wiped (reconnect / restart) or
        never populated (a ``sys_session_create`` child).
    :param agent_name: Human-readable bound agent name, e.g.
        ``"cursor-native-ui"``. Used as the sub-agent label when rebuilding a
        work entry for a child the server did not record a ``sub_agent_name``
        for. ``None`` when unbound / the fetch failed.
    :param wrapper_label: The child's ``omnigent.wrapper`` label, e.g.
        ``"codex-native-ui-subagent"`` for a Codex-owned thread. Carried into
        a rebuilt work entry so wake suppression keyed on the child's
        ownership survives a reconnect / restart. ``None`` when unlabelled /
        the fetch failed.
    :param harness: Server-reported effective harness, or the initialization
        envelope's override, for resource launches after reconnect.
    :param parent_owned: ``True`` for a native/ACP transcript mirror, whose
        ``sub_agent_name`` is a display name rather than a declared child.
    """

    ok: bool
    status_code: int | None
    created_at: float
    workspace: str | None
    agent_id: str | None
    sub_agent_name: str | None = None
    parent_session_id: str | None = None
    agent_name: str | None = None
    wrapper_label: str | None = None
    harness: str | None = None
    parent_owned: bool = False
    factory_role_automation: bool = False


@dataclasses.dataclass(frozen=True)
class _SessionInitContext:
    """Metadata source selected before shared session initialization runs."""

    envelope: RunnerSessionInitEnvelope | None

    @property
    def labels(self) -> Mapping[str, str] | None:
        """Return server-supplied labels, or ``None`` on the legacy path."""
        return self.envelope.snapshot.labels if self.envelope is not None else None

    @property
    def routing_class(self) -> SessionRoutingClass:
        """Return the session's Smart Routing class.

        The legacy path carries no snapshot, so it reads as plain — a
        session whose routing state cannot be established must not pay any
        routing-path cost.
        """
        if self.envelope is None:
            return PLAIN_SESSION
        snapshot = self.envelope.snapshot
        return routing_class_from_snapshot(
            cost_control_mode=snapshot.cost_control_mode_override,
            harness_override=snapshot.harness_override,
            labels=snapshot.labels,
        )


# Language constant the omnigent YAML translator stamps on callable-backed
# tools (omnigent/spec/omnigent.py:OMNIGENT_TOOL_LANGUAGE). Duplicated rather
# than imported to avoid pulling the heavy translator module in for one
# string — same rationale as omnigent/tools/local_callable.py.
_OMNIGENT_CALLABLE_LANGUAGE = "omnigent-python-callable"


def _looks_like_file_path(path: str) -> bool:
    """
    Return whether *path* is a filesystem path rather than a dotted import.

    File-based local tools are discovered as ``tools/python/foo.py`` /
    ``tools/typescript/foo.ts`` — always carrying a path separator and a
    source extension (see :func:`omnigent.spec.parser._discover_local_tools`).
    Callable-backed tools store a dotted import path (``pkg.mod.func``) in the
    same field — no separator, no source extension. This structural test is
    the primary guard so a rename of the callable-tool *language* string can
    never reintroduce the workdir-mangling bug.

    :param path: A :class:`LocalToolInfo` ``path`` value.
    :returns: ``True`` when *path* is a file path safe to resolve onto the
        workdir; ``False`` for dotted import paths.
    """
    return "/" in path or os.sep in path or path.endswith((".py", ".ts"))


def _spec_with_workdir_paths(
    spec: AgentSpec | None,
    workdir: Path | None,
) -> AgentSpec | None:
    if workdir is None or spec is None:
        return spec
    local_tools = getattr(spec, "local_tools", None)
    if not local_tools:
        return spec
    resolved_tools: list[LocalToolInfo] = []
    changed = False
    for info in local_tools:
        path = getattr(info, "path", None)
        # Only resolve genuine file paths onto the workdir. Callable-backed
        # tools store a dotted import path (``pkg.mod.func``) in the same
        # field; joining that to the workdir corrupts it, the import fails,
        # the tool never registers, and any tool_call policy narrowed to it
        # can never fire. The structural file-vs-dotted check is the primary
        # guard; the language check is belt-and-suspenders.
        if (
            path
            and getattr(info, "language", None) != _OMNIGENT_CALLABLE_LANGUAGE
            and _looks_like_file_path(path)
            and not Path(path).is_absolute()
        ):
            resolved_tools.append(dataclasses.replace(info, path=str((workdir / path).resolve())))
            changed = True
        else:
            resolved_tools.append(info)
    if not changed:
        return spec
    return dataclasses.replace(spec, local_tools=resolved_tools)


@dataclasses.dataclass
class TurnDispatch:
    """
    Runner-side dispatch context for a single turn.

    Carries metadata the runner needs for harness resolution,
    MCP schema injection, and system prompt — separated from
    the harness message body so no field-stripping is needed.

    :param agent_id: Agent identifier for spec resolution,
        e.g. ``"ag_abc123"``.
    :param harness: Harness type, e.g. ``"openai-agents"``.
    :param has_mcp_servers: Whether to inject MCP tool schemas.
    :param instructions: System prompt for the LLM.
    :param agent_version: Spec version for invalidation.
    :param spawn_env: Harness subprocess environment overrides.
    :param spec_entry: This turn's selected spec after its start policy completed.
    :param client_side_tool_names: Names of request-supplied
        client-side tools for this turn (e.g. ``{"Read", "Glob"}``).
        These are executed by the caller, not the runner, so the
        proxy_stream relays their ``action_required`` events upstream
        to tunnel rather than dispatching them locally.
    """

    agent_id: str | None = None
    harness: str | None = None
    has_mcp_servers: bool = False
    instructions: str | None = None
    agent_version: int | None = None
    spawn_env: dict[str, str] | None = None
    spec_entry: _SpecEntry | None = None
    client_side_tool_names: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class _HarnessLaunch:
    """Keep a selected worker's environment and gated spec together for its turn."""

    harness: str
    spawn_env: dict[str, str] | None
    spec_entry: _SpecEntry | None


class _CopyOnWriteSetupError(ValueError):
    """Distinguish disposable-workspace refusal from other launch validation."""


def _agent_start_policy_failure(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "error": "agent_start_policy_unevaluable",
            "detail": _client_safe_error_detail(exc, context="agent start policy"),
        },
    )


def _copy_on_write_setup_failure(session_id: str, exc: ValueError) -> JSONResponse:
    _logger.warning("copy_on_write setup failed for %s", session_id, exc_info=exc)
    return JSONResponse(
        status_code=400,
        content={
            "error": "copy_on_write_setup_failed",
            "detail": _client_safe_error_detail(exc, context="copy_on_write setup"),
            "hint": "Use executor.harness=openai-agents; start a new session after "
            "changing copy_on_write paths.",
        },
    )


@dataclasses.dataclass
class InstructionComposition:
    """Runner-local, never-serialized view of this turn's instruction state.

    Computed once inside ``_stream_message_to_harness`` (the point where the
    background and direct-stream dispatch paths converge) and consumed
    in-process by the single delivery-gap warn check and by delivery
    channels (opencode-native, hermes) that must not leak the fabricated
    ``"You are a helpful assistant."`` fallback. Never attached to
    ``TurnDispatch``, ``MessageEvent``, ``CreateResponseRequest``, or
    ``ExecutorConfig`` — the wire shape is unchanged from today.

    :param authored_present: Whether ``AgentSpec.instructions`` is
        non-empty/non-whitespace, resolved pre-composition.
    :param composed: The meaningful composed text (author + applicable
        framework instructions), or ``None`` if there is truly nothing.
    """

    authored_present: bool
    composed: str | None


# Automatic notification retries can last 24 hours (notifications.PENDING_MAX_AGE_SECONDS).
_TAKEN_STORED_TTL_S = 24 * 60 * 60
_TAKEN_STORED_MAX = 256
# A steer the harness may hold but could not confirm is not resent, so the person checks.
_UNCONFIRMED_STEER_NOTICE = {
    "source": "harness",
    "code": "native_steer_delivery_unconfirmed",
    "title": "Message delivery is unconfirmed",
    "message": (
        "A message sent while the agent was working may not have reached it, "
        "and it was not sent again."
    ),
    "remediation": "Check the native terminal for the message before sending it again.",
}


@dataclasses.dataclass(frozen=True)
class _TakenInput:
    accepted_at: float
    delivery_attempt_id: str | None


def _taken_input(body: Mapping[str, Any]) -> _TakenInput:
    attempt = body.get("delivery_attempt_id")
    return _TakenInput(time.monotonic(), attempt if isinstance(attempt, str) else None)


class _TakenInputIds(dict[str, _TakenInput]):
    """Current turn identities and bounded recent stored identities in one taken index.

    A runner restart loses this in-memory record of accepted inputs.
    """

    def __init__(self) -> None:
        super().__init__()
        self.stored: OrderedDict[str, _TakenInput] = OrderedDict()

    def expire(self) -> None:
        before = time.monotonic() - _TAKEN_STORED_TTL_S
        while self.stored and next(iter(self.stored.values())).accepted_at < before:
            self.stored.popitem(last=False)

    def remember(self, stored_id: str, accepted: _TakenInput) -> None:
        self.expire()
        self.stored[stored_id] = accepted
        self.stored.move_to_end(stored_id)
        while len(self.stored) > _TAKEN_STORED_MAX:
            self.stored.popitem(last=False)

    def accepted(self, stored_id: str) -> _TakenInput | None:
        self.expire()
        return self.stored.get(stored_id)


@dataclasses.dataclass(frozen=True)
class _InboxWakeDelivery:
    trigger_id: str
    stable_id: str
    is_rewake: bool
    notice_key: str
    deadline: float | None = None
    eligible: Callable[[], bool] | None = None
    question_wake: ChildQuestionWake | None = None


def _taken_input_identities(body: Mapping[str, Any]) -> set[str]:
    """Keep persisted and native stable aliases in the same acceptance index."""
    identities: set[str] = set()
    for field, kind in (
        ("persisted_item_id", "stored"),
        ("stable_id", "stable"),
        ("input_stable_id", "stable"),
    ):
        value = body.get(field)
        if isinstance(value, str) and value:
            identities.add(f"{kind}:{value}")
    return identities


def _history_message_from_body(body: _JsonObject) -> _JsonObject:
    """Preserve the persisted initiating item when recording an incoming message."""
    return {
        "type": "message",
        "role": body.get("role", "user"),
        "content": body.get("content", []),
        "id": body.get("persisted_item_id"),
    }


def _wrap_as_message_event(body: _JsonObject) -> _JsonObject:
    """
    Adapt a ``CreateResponseRequest``-shaped body into a
    :class:`MessageEvent` body for the harness's discriminated
    ``POST /v1/sessions/{id}/events`` endpoint.

    The runtime still synthesizes ``CreateResponseRequest``-shaped
    bodies internally to drive harness turns; this helper renames
    ``input`` → ``content`` and stamps the discriminator
    (``type="message"``) and role (``role="user"``) fields without
    copying every other field by name — the harness's
    :class:`MessageEvent` accepts arbitrary extras and forwards them
    onto its synthesized :class:`CreateResponseRequest`, so
    passthrough is automatic.

    :param body: The runner's incoming JSON body, e.g.
        ``{"model": "agent", "input": [...], "tools": [...]}``.
    :returns: A new dict in :class:`MessageEvent` shape, e.g.
        ``{"type": "message", "role": "user", "model": "agent",
        "content": [...], "tools": [...]}``. Does not mutate the
        input dict.
    """
    event_body = dict(body)
    event_body["type"] = "message"
    event_body["role"] = "user"
    if "input" in event_body:
        event_body["content"] = event_body.pop("input")
    return event_body


class _ContextWindowOverflow(Exception):
    """
    Raised and caught inside ``proxy_stream`` when the harness reports a
    context-window overflow, so both live and background turns end the
    same way.

    :param max_tokens: The model's context window.
    :param actual_tokens: The prompt size that overflowed.
    :param detail_message: Original rejection text to surface verbatim in the
        error detail (e.g. a deployment byte-cap message carrying its byte
        sizes), kept instead of the token-count approximation when present.
    """

    def __init__(
        self,
        max_tokens: int,
        actual_tokens: int,
        *,
        detail_message: str | None = None,
    ) -> None:
        self.max_tokens = max_tokens
        self.actual_tokens = actual_tokens
        self.detail_message = detail_message
        super().__init__(f"context window exceeded: {actual_tokens} > {max_tokens}")


_CONTEXT_OVERFLOW_PATTERNS = (
    "context_length_exceeded",
    "context window",
    "maximum context length",
    "prompt is too long",
)


def _is_context_overflow_error(
    event: _JsonObject,
) -> tuple[int, int, str | None] | None:
    """
    Check if a ``response.failed`` SSE event indicates a context-window overflow.

    :param event: The parsed SSE event dict.
    :returns: ``(max_tokens, actual_tokens, detail_message)`` on overflow, else
        ``None``. ``detail_message`` carries a byte-cap rejection's raw text and
        is ``None`` for token-shaped overflows, which have no extra detail.
    """
    if event.get("type") != "response.failed":
        return None
    error = cast(_JsonObject, event.get("error", {}))
    raw = str(error.get("message", ""))
    msg = raw.lower()
    # Parse byte-cap rejections (request first, limit second) ahead of the
    # generic gate so the numeric fallback can't invert the pair; size-less
    # content-length phrases stay generic. Sizes are expressed as tokens.
    size_overflow = detect_request_size_overflow(msg)
    if size_overflow is not None:
        return (
            size_overflow.approx_limit_tokens,
            size_overflow.approx_request_tokens,
            raw,
        )
    if not any(pat in msg for pat in _CONTEXT_OVERFLOW_PATTERNS):
        return None
    actual_gt_max = re.search(r"(\d{4,})\D*>\D*(\d{4,})", msg)
    if actual_gt_max is not None:
        return int(actual_gt_max.group(2)), int(actual_gt_max.group(1)), None

    numbers = re.findall(r"(\d{4,})", msg)
    if len(numbers) >= 2:
        return int(numbers[-2]), int(numbers[-1]), None
    if len(numbers) == 1:
        return int(numbers[0]), int(numbers[0]) + 1, None
    return 128000, 128001, None


def _response_failed_payload(
    error: Mapping[str, object],
    source: str = "execution",
    *,
    input_identity: Mapping[str, object] | None = None,
) -> _JsonObject:
    """Build a failure envelope with required error fields and a legacy mirror."""
    failure_error = {**_normalize_turn_error(error), **error}
    payload: _JsonObject = {
        "type": "response.failed",
        "source": source,
        "response": {"status": "failed", "error": failure_error},
        "error": failure_error,
    }
    payload.update(input_attributes(input_identity))
    return payload


def _response_failed_event(
    error: Mapping[str, object],
    source: str = "execution",
    *,
    input_identity: Mapping[str, object] | None = None,
) -> bytes:
    """
    Encode one ``response.failed`` SSE frame.

    Keep a top-level ``error`` mirror for older tests/debuggers that
    inspected the legacy runner proxy shape directly.

    :param error: Error payload to place under ``response.error``,
        e.g. ``{"code": "connection_error", "message": "dropped"}``.
    :param source: Where the fault originated -- ``"llm"`` for
        inference/context errors, ``"harness"`` for Claude Code/harness
        process failures, ``"execution"`` for runner configuration
        or infrastructure failures.  Forwarded as-is to the AP server
        so it can persist the right ``ErrorData.source``.
    :returns: UTF-8 encoded SSE frame bytes.
    """
    payload = json.dumps(
        _response_failed_payload(
            error,
            source=source,
            input_identity=input_identity,
        )
    )
    return f"event: response.failed\ndata: {payload}\n\n".encode()


def _is_mcp_tool_schema(schema: object) -> bool:
    """Whether *schema* is an MCP tool, whose name is namespaced ``server__tool``."""
    return (
        isinstance(schema, dict)
        and isinstance(schema.get("name"), str)
        and "__" in cast(str, schema.get("name"))
    )


def _inject_mcp_schemas(
    event_body: _JsonObject,
    mcp_schemas: list[_JsonObject],
) -> None:
    """Append *mcp_schemas* to ``event_body["tools"]`` in place.

    Preserves any existing tools (builtins / client-side from the AP
    server) and adds MCP schemas after them. No-op when *mcp_schemas*
    is empty. See ``designs/RUNNER_MCP.md`` §Schema injection.

    Skips schemas already present by name: the per-session tool cache
    also folds in MCP schemas, and codex rejects duplicate tool names.
    """
    if not mcp_schemas:
        return
    existing = cast(list[_JsonObject], event_body.get("tools") or [])
    existing_names = {t.get("name") for t in existing if t.get("name")}
    new_schemas = [s for s in mcp_schemas if s.get("name") not in existing_names]
    event_body["tools"] = list(existing) + new_schemas


def _schema_tool_name(schema: _JsonObject) -> str | None:
    """
    Extract a tool's function name from its OpenAI-format schema.

    :param schema: A tool schema dict in nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "Read", ...}}``.
    :returns: The tool name (e.g. ``"Read"``), or ``None`` when the
        schema is malformed / missing the ``function.name`` field.
    """
    function = schema.get("function")
    if isinstance(function, dict):
        name = function.get("name")
        return name if isinstance(name, str) else None
    return None


def _merge_request_client_tools(
    spec_tools: list[_JsonObject],
    client_tools: list[_JsonObject],
) -> list[_JsonObject]:
    """
    Append request-supplied client-side tools to the spec tool schemas.

    The runner-native session path assembles the harness tool list from
    the agent spec's builtin + MCP schemas only. Client-side tools the
    caller registers on the event (``request.tools`` — e.g. a REPL's
    ``Read`` / ``Write`` / ``Glob``) must also reach non-native harnesses
    so the model can emit them. The resulting call is not in
    ``_ALL_LOCAL_TOOLS``, so ``dispatch_tool_locally`` relays the
    ``action_required`` event upstream and it tunnels back to the caller.
    Without this merge the schemas never reach the executor and the model
    cannot invoke client tools at all.

    Builtins win on a name clash: a request tool must not shadow a
    policy-enforced server-side builtin of the same name.

    :param spec_tools: Spec-derived builtin + MCP tool schemas, each in
        nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "load_skill", ...}}``.
    :param client_tools: Request-supplied client-side tool schemas in the
        same nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "Read", ...}}``.
    :returns: ``spec_tools`` followed by the named client tools whose names
        don't collide with a spec tool. Non-dict and nameless client
        entries are dropped. A fresh list; inputs are not mutated. Empty
        when both inputs are empty.
    """
    seen: set[str] = {
        name
        for t in spec_tools
        if isinstance(t, dict) and (name := _schema_tool_name(t)) is not None
    }
    merged: list[_JsonObject] = list(spec_tools)
    for tool in client_tools:
        if not isinstance(tool, dict):
            continue
        name = _schema_tool_name(tool)
        # Drop nameless/malformed entries: the executor rejects an unnamed
        # FunctionTool, so forwarding one would only risk a hard error.
        if name is None or name in seen:
            continue
        seen.add(name)
        merged.append(tool)
    return merged


def _should_dispatch_tool_locally(
    tool_name: str,
    *,
    dispatch: TurnDispatch | None,
    is_mcp: bool,
    is_runner_builtin: bool,
    is_spec_local: bool,
) -> bool:
    """
    Decide whether the runner dispatches *tool_name* locally vs. relays it.

    Client-side (request-supplied) tools execute on the caller, so their
    ``action_required`` events must relay upstream to tunnel — dispatching
    them locally would error ``"<tool> not in local dispatch table"``. Every
    other tool keeps the prior behavior, including the ``dispatch is not
    None`` catch-all that covers spec-local / UC / spec-callable tools in
    session-native mode.

    :param tool_name: The tool the LLM called, e.g. ``"Read"`` or
        ``"sys_session_send"``.
    :param dispatch: The turn's :class:`TurnDispatch` (carries
        ``client_side_tool_names``), or ``None`` on the legacy path.
    :param is_mcp: ``True`` when *tool_name* is an MCP-server tool for
        this turn.
    :param is_runner_builtin: ``True`` when *tool_name* is a
        runner-dispatched builtin (``should_dispatch_locally(tool_name)``).
    :param is_spec_local: ``True`` when *tool_name* is a spec-declared
        local python/callable tool.
    :returns: ``True`` to dispatch locally on the runner; ``False`` to
        relay the ``action_required`` event upstream (client-side tunnel).
    """
    if dispatch is not None and tool_name in dispatch.client_side_tool_names:
        return False
    return dispatch is not None or is_mcp or is_runner_builtin or is_spec_local


def _normalize_turn_error(error: Mapping[str, object]) -> dict[str, str]:
    """
    Coerce a turn-failure ``error`` dict into a ``{code, message}`` shape.

    The ``error`` dicts passed to :func:`_on_proxy_stream_end` vary by
    call site: most carry ``{"message": "..."}`` (and sometimes
    ``"type"``), but a few carry only ``{"status": <http status>}``.
    The wire ``SessionStatusEvent.error`` field (``ErrorDetail``)
    requires both ``code`` and ``message``, so this normalizes every
    shape into one the schema accepts, never raising on a missing key.
    The result is what gets published on the ``failed`` status event
    and ultimately rendered as the REPL's terminal error line.

    A harness ``response.failed`` error already names its failure in ``code``;
    that code is kept so the failed status edge and the persisted error item
    describe one failure the same way (the web UI de-duplicates them by code
    and message). ``type`` is the legacy spelling; ``runner_error`` is the
    fallback for setup failures that carry neither.

    :param error: Raw error dict from a ``_on_proxy_stream_end`` call,
        e.g. ``{"message": "turn setup failed: ..."}``,
        ``{"code": "agent_startup_pending", "message": "..."}`` or
        ``{"status": 502}``.
    :returns: A dict with ``code`` and ``message`` string keys, e.g.
        ``{"code": "runner_error", "message": "turn setup failed: ..."}``.
        Falls back to a generic message when none is present.
    """
    raw_message = error.get("message")
    if isinstance(raw_message, str) and raw_message.strip():
        message = raw_message
    elif "status" in error:
        message = f"turn failed (status {error['status']})"
    else:
        message = "turn failed"
    code = "runner_error"
    for key in ("code", "type"):
        raw_code = error.get(key)
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
            break
    return {"code": code, "message": message}


def _harness_error_response_error(response: object) -> dict[str, str]:
    """
    Convert a non-streaming harness error response into a turn failure.

    For example, ``{"error": "harness_spawn_failed", "detail": "See runner log"}``
    becomes ``{"message": "harness_spawn_failed: See runner log"}``. Missing or
    malformed bodies fall back to a short raw-body preview or a generic message.

    :param response: Response returned instead of a ``StreamingResponse``.
    :returns: An error dict suitable for :func:`_on_proxy_stream_end`.
    """
    text = ""
    # A stub response without a body, a body that is not bytes, or bytes
    # that are not UTF-8 all fall back to the generic message below.
    with contextlib.suppress(UnicodeDecodeError, AttributeError, TypeError):
        text = bytes(cast(Any, response).body).decode("utf-8")
    payload: object = None
    with contextlib.suppress(ValueError):
        payload = json.loads(text)
    if isinstance(payload, dict):
        raw_detail = payload.get("detail")
        raw_code = payload.get("error")
        if isinstance(raw_code, dict):
            return _normalize_turn_error(raw_code)
        detail = raw_detail.strip() if isinstance(raw_detail, str) else ""
        code = raw_code.strip() if isinstance(raw_code, str) else ""
        if code == ErrorCode.SESSION_AGENT_MISSING:
            # A lifecycle condition the web UI explains; keep its code and text.
            return {"code": code, "message": detail or SESSION_AGENT_MISSING_MESSAGE}
        if code == ErrorCode.SUB_AGENT_UNRESOLVED:
            return {"code": code, "message": detail or SUB_AGENT_UNRESOLVED_MESSAGE}
        if code and detail:
            return {"message": f"{code}: {detail}"}
        if detail:
            return {"message": detail}
        if code:
            return {"message": code}
    return {"message": text.strip()[:200] or "harness returned error response"}


# Per-session timer registry. Keyed by session_id → {timer_id → Task}.
_session_timers: dict[str, dict[str, asyncio.Task[None]]] = {}


def _has_live_async_tasks(
    session_async_tasks: Mapping[
        str,
        Mapping[str, tuple[asyncio.Task[object], asyncio.Event]],
    ],
) -> bool:
    """Return whether an async-tool registry contains unfinished work."""
    return any(
        not task.done()
        for handles in session_async_tasks.values()
        for task, _cancel_event in handles.values()
    )


def register_timer(
    session_id: str,
    timer_id: str,
    task: asyncio.Task[None],
) -> None:
    """
    Register an active timer task for a session.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer identifier, e.g. ``"timer_a1b2..."``.
    :param task: The asyncio.Task running the timer loop.
    """
    _session_timers.setdefault(session_id, {})[timer_id] = task


def unregister_timer(session_id: str, timer_id: str) -> None:
    """
    Remove a timer from the registry on completion or cancel.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer to remove.
    """
    timers = _session_timers.get(session_id)
    if timers is not None:
        timers.pop(timer_id, None)


def cancel_timer(session_id: str, timer_id: str) -> bool:
    """
    Cancel a timer by ID.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer to cancel.
    :returns: True if found and cancelled, False otherwise.
    """
    timers = _session_timers.get(session_id)
    if timers is None:
        return False
    task = timers.pop(timer_id, None)
    if task is None or task.done():
        return False
    task.cancel()
    return True


# Module-level ref to _session_agent_ids. Populated inside
# create_runner_app; read by tool_dispatch._execute_subagent_tool.
_session_agent_ids_ref: dict[str, str] = {}

# Module-level ref to _session_histories. Populated inside
# create_runner_app; used by tests to inspect in-memory history.
_session_histories_ref: dict[str, list[_JsonObject]] = {}

# Module-level ref to _session_event_queues. Populated inside
# create_runner_app; used by tests to inspect the queue an SSE
# subscriber would have read (events published synchronously by
# ``_publish_event`` are visible by the time the producer's await
# call returns, so tests don't need to subscribe to the HTTP
# ``/stream`` endpoint just to assert on emitted events).
_session_event_queues_ref: dict[str, asyncio.Queue[_JsonObject | None]] = {}


def get_session_agent_id(session_id: str) -> str | None:
    """
    Return the durable agent_id for a session.

    :param session_id: Session/conversation ID, e.g.
        ``"conv_abc123"``.
    :returns: The agent_id, or ``None`` if not found.
    """
    return _session_agent_ids_ref.get(session_id)


# Repeated invocations share a filesystem scan; installed skills become
# resolvable after at most one minute without restarting the runner.
_SESSION_SKILLS_CACHE_TTL_SECONDS = 60.0
_SESSION_INIT_ENVELOPE_TTL_SECONDS = 60.0


def create_runner_app(
    *,
    process_manager: HarnessProcessManager | None = None,
    spec_resolver: SpecResolver | None = None,
    spec_workdir_cleanup: Callable[[str], Awaitable[None]] | None = None,
    spec_workdir_discard: Callable[[str, Path], Awaitable[None]] | None = None,
    server_client: httpx.AsyncClient,
    mcp_reattach_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    runner_workspace: Path | None = None,
    per_session_workspace: bool = True,
    mcp_manager: RunnerMcpManager | None = None,
    auth_token: str | None = None,
    auth_token_factory: Callable[[], str | None] | None = None,
    native_pane_idle_timeout_s: float | None = None,
) -> FastAPI:
    """Build a fresh runner FastAPI app.

    :param process_manager: Pre-started HarnessProcessManager.
        ``None`` → scaffold mode (501 stubs).
    :param spec_resolver: Async callback ``(agent_id) -> AgentSpec | None``.
        For in-process: wraps the server's agent cache.
        For out-of-process: wraps HTTP fetch to GET /v1/agents/{id}/contents.
        ``None`` → runner falls back to body-supplied hints (test path).
    :param spec_workdir_cleanup: Async callback ``(session_id) -> None`` that
        removes a session's extracted bundle directories. Called on session
        delete, after the session's resources have been released.
    :param spec_workdir_discard: Async callback ``(session_id, workdir) -> None``
        that removes one extraction the session no longer uses, e.g. the
        parent bundle of a refused sub-agent.
    :param server_client: httpx.AsyncClient pointed at the AP
        server's public API. Used by the runner for
        elicitation/approval forwarding.
        In-process: pointed at the Omnigent ASGI app.
        Out-of-process: pointed at the server's HTTP URL.
    :param mcp_reattach_client_factory: Open an independently owned server client
        after a tunnel reconnect, preserving server authentication and routing.
    :param terminal_registry: TerminalRegistry instance for
        runner-local terminal tool dispatch (Phase 2).
        ``None`` → terminal tools relay upstream.
    :param runner_workspace: Optional local workspace path passed
        by the CLI when the runner owns filesystem tools for a
        remote app server session.
    :param per_session_workspace: ``True`` (default) isolates each
        session under a subdirectory of *runner_workspace*.
        Single-user CLI runners pass ``False`` so the agent sees the
        project root. No effect when *runner_workspace* is ``None``.
    :param mcp_manager: Optional :class:`RunnerMcpManager` owning
        this runner's MCP pool. ``None`` skips MCP injection
        (test path).
    :param auth_token: Optional bearer token that callers must
        present in the ``Authorization`` header.  When set, every
        request except ``GET /health`` is rejected with 401 if
        the token is missing or wrong.  ``None``
        disables auth (in-process / test path).
    :param auth_token_factory: Refresh-capable server bearer factory owned by
        the runner process. Native terminal helpers reuse it instead of
        resolving host credentials again for every terminal launch.
    :param native_pane_idle_timeout_s: Resolved native-pane idle timeout. ``0``
        disables reaping; ``None`` uses the pane environment override or default.
        Sub-agent panes are capped at the native-pane default window.
    """
    import hmac

    # A refused sub-agent session is remembered so later requests refuse it
    # again without re-downloading and re-extracting the parent bundle.
    _session_sub_agent_refusals: dict[str, _SubAgentRefusal] = {}
    if spec_resolver is not None:
        spec_resolver = _refusal_checked_spec_resolver(
            spec_resolver,
            _session_sub_agent_refusals,
            lambda session_id: _reuse_sub_agent_refusal(session_id),
        )

    app = FastAPI(title="omnigent-runner")

    from omnigent.runner.logging_context import RunnerLogContextMiddleware

    app.add_middleware(RunnerLogContextMiddleware)
    mcp_execution_registry = McpExecutionRegistry()
    app.state.mcp_execution_registry = mcp_execution_registry

    # Set as soon as SIGINT/SIGTERM is handled, so a required terminal that
    # dies with the runner's process group is not reported as a crash.
    _shutting_down = asyncio.Event()
    app.state.shutting_down = _shutting_down

    from omnigent.runtime import telemetry

    telemetry.instrument_fastapi_app(app)

    if auth_token is not None:
        _expected_token = auth_token

        @app.middleware("http")
        async def _runner_auth_middleware(
            request: Request,
            call_next: Callable[[Request], Awaitable[Response]],
        ) -> Response:
            if request.url.path == "/health":
                return await call_next(request)
            client = request.scope.get("client")
            if client is not None and client[0] == "tunnel":
                return await call_next(request)
            auth_header = request.headers.get("authorization", "")
            if auth_header.startswith("Bearer "):
                provided = auth_header[7:]
            else:
                provided = ""
            if not provided or not hmac.compare_digest(provided, _expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing runner auth token"},
                )
            return await call_next(request)

    if terminal_registry is not None:
        from omnigent.runtime import _globals as _rt_globals

        _rt_globals._terminal_registry = terminal_registry

    _version_cache: dict[str, int] = {}  # conversation_id → last seen agent_version
    # session_id → unresolved root spec; never the selection for a named sub-agent.
    _session_root_spec_cache: dict[str, _SpecEntry] = _SubAgentScopedSpecCache(
        lambda session_id: _session_sub_agent_names.get(session_id),
        lambda _session_id, _entry, _name: False,
        lambda session_id: _evict_session_spec(session_id),
    )
    _resp_to_conv: dict[str, str] = {}  # harness response_id → conversation_id
    _live_response_id: dict[str, str] = {}
    _live_mcp_turns: dict[str, McpTurnContext] = {}
    _turn_occurrences: dict[str, ScheduledRunLogContext | None] = {}
    app.state.live_response_id = _live_response_id
    _session_start_cache: dict[str, float] = {}  # session_id → registered start time
    # Sessions this process has initialized, so a re-init can tell it already had the runtime.
    _initialized_runtimes: set[str] = set()
    host_restart_notices = HostRestartNotices(
        data_dir() / "runners" / "session-starts",
        host_id=os.environ.get(RUNNER_SLICE_KEY_ENV_VAR),
        boot_id=runner_boot_id(),
    )
    # session_id → session AgentSpec, scoped to the sub-agent the session names.
    _session_spec_cache: _SubAgentScopedSpecCache = _SubAgentScopedSpecCache(
        lambda session_id: _session_sub_agent_names.get(session_id),
        lambda session_id, entry, name: _cached_entry_selected_for(session_id, entry, name),
        lambda session_id: _evict_session_spec(session_id),
    )
    # session_id → the harness the session actually runs, when it differs from
    # the spec's. Smart Routing pins a routed child's harness on the
    # conversation and forwards it as ``harness_override``; without this record
    # every spec-derived read (native-vs-SDK checks above all) still answers
    # with the harness the spec declared, which a routed session is not on.
    _session_harness_overrides: dict[str, str] = {}
    _session_spec_start_harness: dict[str, tuple[_SpecEntry, str]] = {}
    # session_id → (cached entry, the sub_agent_name it was selected for). A
    # parent cached before the child's name was known must not pass as the child.
    _session_spec_sub_agent: dict[str, tuple[_SpecEntry, str | None]] = {}

    def _cached_entry_selected_for(
        session_id: str, entry: object, sub_agent_name: str | None
    ) -> bool:
        """Whether *entry* is the session's cached spec, selected for *sub_agent_name*."""
        selected = _session_spec_sub_agent.get(session_id)
        return selected is not None and selected[0] is entry and selected[1] == sub_agent_name

    def _evict_session_spec(session_id: str) -> None:
        """Drop a session's cached specs and the state derived from them."""
        dict.pop(_session_spec_cache, session_id, None)
        dict.pop(_session_root_spec_cache, session_id, None)
        _session_spec_start_harness.pop(session_id, None)
        _session_spec_sub_agent.pop(session_id, None)
        _session_skills_cache.pop(session_id, None)

    def _gated_session_spec_entry(
        session_id: str, harness: str | None = None
    ) -> _SpecEntry | None:
        """Reuse only this exact entry's completed gate for the selected harness."""
        entry = _session_spec_cache.get(session_id)
        provenance = _session_spec_start_harness.get(session_id)
        if entry is None or provenance is None or provenance[0] is not entry:
            return None
        spec = _unwrap_resolved_spec(entry)
        if spec is None:
            return None
        selected = (
            canonicalize_harness(harness)
            if harness
            else _session_harness_name(session_id, spec=spec)
        )
        return entry if provenance[1] == selected else None

    # session_id → effective revision of the bundle and MCP selections
    _session_agent_revisions: dict[str, str] = {}
    _session_snapshot_cache: dict[str, _SessionSnapshot] = {}  # session_id → snapshot
    _session_snapshot_locks: dict[str, asyncio.Lock] = {}  # session_id → snapshot fetch lock
    _session_spec_locks: dict[str, asyncio.Lock] = {}  # session_id → spec resolution lock
    _session_init_tasks: dict[
        tuple[str, str, str | None, str | None], asyncio.Task[JSONResponse]
    ] = {}
    _recovery_turn_ids: dict[str, set[str]] = {}
    _recovery_blocked_sessions: set[str] = set()
    _session_init_envelopes: dict[str, tuple[float, RunnerSessionInitEnvelope]] = {}
    # session_id → canonical reasoning effort, seeded from the session-init
    # snapshot and updated by ``effort_change``. In-process harnesses learn the
    # effort only from the forwarded turn body, which is built field by field.
    _session_reasoning_effort: dict[str, str] = {}
    _session_skills_cache: dict[
        str, tuple[float, list[SkillSpec], bool, bool, frozenset[str]]
    ] = {}
    _session_workspace_cache: dict[str, str | None] = {}  # session_id → workspace path
    # session_id → Genie permission mode, from the launch args at init and the latest turn
    # that named one; turns that carry none (recovery, catch-up) run in it.
    _session_genie_modes: dict[str, str] = {}
    _session_cursor_model_names: dict[str, dict[str, str]] = {}
    _session_claude_launch_configs: dict[str, ClaudeNativeUcodeConfig | None] = {}
    _session_claude_launch_config_tasks: dict[
        str, asyncio.Task[ClaudeNativeUcodeConfig | None]
    ] = {}
    # Claude's session listing IS the shared launch catalog: the same
    # fingerprint-keyed store file the launch resolved against and the
    # host's pre-launch picker serves — identical by construction, no
    # separate composition. Rows are re-read from the store once
    # ``_CLAUDE_MODEL_OPTIONS_CACHE_TTL_S`` passes (so its background
    # re-probe reaches the picker) and dropped whenever the launch config is
    # recorded or dropped, so a relaunch under another provider never serves
    # the previous one's rows. Entries pair a ``time.monotonic()`` deadline
    # with the rows. A cold store pays one probe: a short inline wait answers
    # a warm one, past that the endpoint answers 503 (the server's fetch
    # retries those) while the store's single-flight probe completes in the
    # background.
    _claude_model_options_rows: dict[str, tuple[float, list[dict[str, object]]]] = {}

    async def _resolve_session_claude_launch_config(
        session_id: str,
    ) -> ClaudeNativeUcodeConfig | None:
        if session_id in _session_claude_launch_configs:
            return _session_claude_launch_configs[session_id]
        task = _session_claude_launch_config_tasks.get(session_id)
        if task is None:
            from omnigent.harnesses.claude_native.main import resolve_native_claude_config

            async def _load() -> ClaudeNativeUcodeConfig | None:
                spec = await _resolve_session_agent_spec(session_id)
                config = await asyncio.to_thread(resolve_native_claude_config, spec=spec)
                _record_session_claude_launch_config(session_id, config)
                return config

            task = asyncio.create_task(_load())
            _session_claude_launch_config_tasks[session_id] = task

            def _forget_completed(
                completed: asyncio.Task[ClaudeNativeUcodeConfig | None],
                sid: str = session_id,
            ) -> None:
                if _session_claude_launch_config_tasks.get(sid) is completed:
                    _session_claude_launch_config_tasks.pop(sid, None)

            task.add_done_callback(_forget_completed)
        return await asyncio.shield(task)

    def _drop_session_claude_launch_config(session_id: str) -> None:
        _session_claude_launch_configs.pop(session_id, None)
        _claude_model_options_rows.pop(session_id, None)
        task = _session_claude_launch_config_tasks.pop(session_id, None)
        if task is not None:
            task.cancel()

    def _record_session_claude_launch_config(
        session_id: str, config: ClaudeNativeUcodeConfig | None
    ) -> None:
        """
        Memoize healthy launch configs; rows listed under the old one retire.
        """
        if config is not None and config.catalog_stale:
            _session_claude_launch_configs.pop(session_id, None)
        else:
            _session_claude_launch_configs[session_id] = config
        _claude_model_options_rows.pop(session_id, None)

    _session_agent_ids = _session_agent_ids_ref  # shared with module-level get_session_agent_id
    _session_sub_agent_names: dict[str, str] = {}
    # Tracks whether the sub-agent was successfully resolved on session create.
    # True = child spec is cached; False = parent kept as fallback after miss.
    # Absent = session has no sub_agent_name or create has not completed.
    _session_sub_agent_resolved: dict[str, bool] = {}
    # Per-conversation set of (harness, InstructionDelivery) pairs already
    # warned about. Keyed by conversation so a session that switches harnesses
    # warns again for the new pair rather than inheriting the old one's silence.
    _instruction_delivery_warned: dict[str, set[tuple[str, InstructionDelivery]]] = {}
    _session_tool_schemas: dict[str, list[_JsonObject]] = {}  # session_id → cached tool schemas
    # session_id → the routing availability its built-in schemas were built under.
    _session_tool_schemas_routing: dict[str, tuple[bool, bool]] = {}
    _session_mcp_spec_hash: dict[str, str] = {}  # session_id → last MCP spec hash
    _session_comment_relays: dict[str, _CommentRelayBinding] = {}

    # Process-lifetime monotonic fill-generation counter per session id.
    # Incremented (never popped) at delete_session so a fill parked across a
    # delete→recreate of the same id sees a changed generation and discards its
    # result instead of publishing stale data into the new session.
    _session_cache_generations: dict[str, int] = {}

    def _session_cache_generation(session_id: str) -> int:
        """Return (and materialize) the generation a cache fill starts under."""
        return _session_cache_generations.setdefault(session_id, 0)

    def _session_cache_generation_is_current(session_id: str, generation: int) -> bool:
        """True only when the captured generation still matches — fill may write."""
        return _session_cache_generations.get(session_id, 0) == generation

    _codex_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _pi_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _opencode_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _cursor_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _kiro_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _goose_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _qwen_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _kimi_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _hermes_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _claude_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _antigravity_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _devin_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    app.state.antigravity_terminal_ensure_locks = _antigravity_terminal_ensure_locks
    # Keyed by native agent key, which is also the pane's terminal name. Launch
    # and ensure paths take a session's lock here; so does the idle pane reaper.
    _native_terminal_ensure_locks = _require_full_native_lock_coverage(
        {
            "claude": _claude_terminal_ensure_locks,
            "codex": _codex_terminal_ensure_locks,
            "pi": _pi_terminal_ensure_locks,
            "cursor": _cursor_terminal_ensure_locks,
            "kiro": _kiro_terminal_ensure_locks,
            "antigravity": _antigravity_terminal_ensure_locks,
            "opencode": _opencode_terminal_ensure_locks,
            "goose": _goose_terminal_ensure_locks,
            "hermes": _hermes_terminal_ensure_locks,
            "qwen": _qwen_terminal_ensure_locks,
            "kimi": _kimi_terminal_ensure_locks,
            "devin": _devin_terminal_ensure_locks,
        }
    )
    app.state.native_terminal_ensure_locks = _native_terminal_ensure_locks
    _repl_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _active_turns: dict[str, asyncio.Task[None] | None] = {}
    app.state.active_turns = _active_turns
    # Conversations whose claude-sdk `/compact` published an up-front
    # `response.compaction.in_progress`. Used to (a) swallow the executor's own
    # later `in_progress` so the web shows a single spinner, and (b) publish a
    # `failed` if the turn produced no compaction, so the spinner is never
    # stranded. Discarded on `response.compaction.completed` (real compaction),
    # else cleared by `_on_proxy_stream_end` — the single turn-end convergence
    # point reached on every exit path (clean end, setup error, cancel).
    _sdk_compact_inprogress: set[str] = set()
    app.state.sdk_compact_inprogress = _sdk_compact_inprogress
    # A stopping turn can still issue tools while interrupt forwarding drains.
    _compaction_stopped_turns: set[str] = set()
    _compaction_controls_inflight: dict[str, int] = {}
    _compaction_cancel_epochs: dict[str, int] = {}
    # Agent-requested compactions waiting for their session to settle; the
    # settle loop consumes each entry.
    _session_compact_pending: set[str] = set()
    app.state.session_compact_pending = _session_compact_pending
    # Sessions whose compaction control is being dispatched right now.
    _session_compact_dispatching: dict[str, asyncio.Task[None]] = {}
    app.state.session_compact_dispatching = _session_compact_dispatching
    _native_pane_status: dict[str, str] = {}
    app.state.native_pane_status = _native_pane_status
    # Sessions whose forwarder reported a running edge it has not closed yet. A web turn
    # can steer into a turn agy's reader already holds open, so a new turn keeps the mark.
    _forwarder_turn_open: set[str] = set()
    # Detached watchers answering a /model confirm dialog that pops after
    # the active turn settles (a mid-turn switch queues in the composer).
    _model_dialog_watchers: set[asyncio.Task[None]] = set()
    _session_message_buffers: dict[str, list[dict[str, Any]]] = {}
    app.state.session_message_buffers = _session_message_buffers
    _claude_prompt_waiters: dict[str, asyncio.Task[None]] = {}
    app.state.claude_prompt_waiters = _claude_prompt_waiters
    # Sessions whose queued Claude message waits for a launcher sign-in.
    _sign_in_holds: dict[str, _SignInHold] = {}
    app.state.sign_in_holds = _sign_in_holds
    # The web message each background turn carries, so a sign-in refusal can queue it again.
    _turn_message_bodies: dict[str, _JsonObject] = {}
    # Whether each live turn has entered its first harness request.
    _turn_handoff_state: dict[str, tuple[int, bool]] = {}
    _author_attribution_sessions: set[str] = set()
    _ingest_next_seq: dict[str, int] = {}
    _ingest_now_serving: dict[str, int] = {}
    _ingest_cond: dict[str, asyncio.Condition] = {}
    # Server pending IDs owned by each session's current turn, including injections.
    _turn_pending_ids: dict[str, _TakenInputIds] = {}
    _interrupted_sessions: set[str] = set()
    app.state.interrupted_sessions = _interrupted_sessions
    # Desynced conversations; cleared when a fresh turn binds.
    _desynced_sessions: set[str] = set()
    app.state.desynced_sessions = _desynced_sessions
    # Required-terminal exits whose handler released the session's harness
    # subprocess. The release closes the httpx client an in-flight
    # ``proxy_stream`` is reading, which surfaces there as a transport error;
    # the stream's failure handler consumes the record to report the exit.
    _required_terminal_exit_errors: dict[str, dict[str, Any]] = {}
    app.state.required_terminal_exit_errors = _required_terminal_exit_errors
    _clean_terminal_exit_responses: dict[str, str | None] = {}
    # Monotonic epoch stamped at each turn bind; lets recovery detect a replacement that ran
    # and finished during a teardown await (slot empty, but epoch advanced).
    _turn_epoch_seq = itertools.count(1)
    _turn_bind_epoch: dict[str, int] = {}
    app.state.turn_bind_epoch = _turn_bind_epoch

    def _log_turn_cancellation_request(session_id: str, origin: str) -> None:
        with contextlib.suppress(Exception):
            _logger.info(
                "Requesting runner turn cancellation",
                extra=debug_event(
                    "runner_turn_cancel_requested",
                    session_id=session_id,
                    cancel_origin=origin,
                    turn_epoch=_turn_bind_epoch.get(session_id),
                    current_response_id=_live_response_id.get(session_id),
                ),
            )

    # Epoch at which desync recovery claimed the terminal token; competing sites skip their
    # ``idle`` only if the epoch still matches.
    _desync_terminalized: dict[str, int] = {}
    app.state.desync_terminalized = _desync_terminalized
    _background_tasks: set[asyncio.Task[Any]] = set()
    # One watcher per session for a pending Databricks sign-in (see _start_sign_in_watch).
    _sign_in_watchers: dict[str, asyncio.Task[None]] = {}
    _subagent_recovery_tasks: dict[str, asyncio.Task[None]] = {}
    _subagent_wake_pending: set[str] = set()
    _latest_child_questions: dict[str, dict[str, Any]] = {}
    _last_rewake_notice: dict[str, str] = {}
    # Parents whose wake POST exhausted its bounded retries while their inbox
    # still held a sub-agent result (typically: the server was down when the
    # child finished). Periodic reconciliation and reconnects retry them.
    _stranded_wake_parents: set[str] = set()
    # actors whose wake a session's server recorded as
    # not run (they lost edit access), so a re-wake announces other actors' results instead.
    # Cleared when the session's next turn starts.
    _wake_not_run_actors: dict[str, set[str]] = {}
    _stranded_wake_kinds: dict[str, _InboxWakeDelivery] = {}
    # Single-flight holder for the paced stranded-wake retry loop, so
    # back-to-back reconnects don't stack concurrent retry loops.
    _stranded_wake_retry_task: list[asyncio.Task[None]] = []
    # Latest finished sys_call_async result per session:
    # (finished_at, handle_id, tool_name, status).
    # (finished_at, handle_id, tool_name, status, dispatching actor or None) per session.
    _latest_async_results: dict[str, tuple[float, str, str, str, str | None]] = {}
    # each session's unread async results by handle,
    # in the same shape, so a wake that was not run can be followed by one for another actor.
    _async_results_by_handle: dict[str, dict[str, tuple[float, str, str, str, str | None]]] = {}
    # Sessions whose background result landed mid-turn; turn end decides on the wake.
    _deferred_async_result_wakes: set[str] = set()

    _session_histories = _session_histories_ref
    _last_server_item_id: dict[str, str] = {}
    _session_event_queues = _session_event_queues_ref
    app.state.session_event_queues = _session_event_queues
    app.state.session_sub_agent_refusals = _session_sub_agent_refusals
    from omnigent.runner.native_input_completion import NativeInputCompletions

    # The runner event loop owns these maps and the optional observer registry.
    native_input_completions = NativeInputCompletions()
    native_completion_markers: dict[str, Path] = {}

    def _disarm_native_completion(session_id: str) -> None:
        from omnigent.native.input_completion import disarm

        disarm(session_id)
        native_input_completions.forget(session_id)
        marker = native_completion_markers.pop(session_id, None)
        if marker is not None:
            marker.unlink(missing_ok=True)

    def _arm_native_completion(session_id: str) -> None:
        from omnigent.native.input_completion import arm

        def observed(kind: str, evidence: Mapping[str, object]) -> None:
            if kind == "codex_end":
                ends = native_input_completions.end_codex(
                    session_id, {**evidence, "native_turn_ended": True}
                )
            elif kind == "claude_boundary":
                ends = native_input_completions.claude_candidate(session_id, evidence)
            elif kind == "claude_receipt":
                native_input_completions.mirror_claude(session_id, evidence)
                ends = []
            else:
                return
            for end in ends:
                _publish_event(session_id, end)
            if not native_input_completions.pending(session_id):
                _disarm_native_completion(session_id)

        arm(session_id, observed)

    _session_inboxes = _session_inboxes_ref
    _session_async_tasks: dict[str, dict[str, tuple[asyncio.Task[str], asyncio.Event]]] = {}
    app.state.session_async_tasks = _session_async_tasks

    def _native_pane_shows_live_work(
        terminals: Any, session_id: str, terminal_name: str, *, include_pane_activity: bool = True
    ) -> bool:
        """Whether a native pane shows live agent work the status edge can miss.

        A pane still redrawing output can read ``idle``, so the status edge alone
        misses it. Reads the same in-memory signals the reaper uses, not its
        tmux calls. A permission hook parked on a verdict is a human wait, which
        ``_human_wait_holds`` bounds instead.

        :param terminals: Terminal registry holding the pane instance.
        :param session_id: Session/conversation id, e.g. ``"conv_abc"``.
        :param terminal_name: Native harness terminal name, e.g. ``"claude"``.
        :param include_pane_activity: Whether recent pane input or output counts.
            Viewing a pane (attach, resize, a redraw) produces both, so callers
            asking about agent work rather than pane liveness pass ``False``.
        :returns: ``True`` when a background agent outlives the settled turn,
            or, with *include_pane_activity*, the pane shows recent input or
            output.
        """
        from omnigent.terminals.pane_reaper import PANE_OUTPUT_BUSY_WINDOW_S

        if resource_registry.session_has_background_agents(session_id):
            return True
        if not include_pane_activity:
            return False
        instance = terminals.get(session_id, terminal_name, "main")
        if instance is None:
            return False
        if instance.client_interaction_within(PANE_OUTPUT_BUSY_WINDOW_S):
            return True
        return instance.screen_changed_within(PANE_OUTPUT_BUSY_WINDOW_S) is True

    # Sessions whose Claude pane reports a background shell still running after
    # its turn ended. Real work: it keeps the runner and its sandbox up, but only
    # while that session's native pane exists, which the pane reaper bounds, so a
    # lost "stopped" edge cannot pin either.
    _sessions_with_background_shell: set[str] = set()
    # When a background shell became the only work sparing each native pane.
    _background_shell_pane_hold_since: dict[str, float] = {}
    app.state.background_shell_pane_hold_since = _background_shell_pane_hold_since

    _human_wait_hold_s = _resolve_human_wait_hold_s()
    # Dialog each native turn is parked on: its latest ``running`` edge's
    # ``blocked_on`` and a serial, so every dialog is its own wait episode.
    _native_dialog_waits: dict[str, tuple[str, int]] = {}
    _dialog_serials = itertools.count(1)
    # Start and logged expiry of each human-wait episode (see ``_human_wait_holds``).
    _human_wait_since: dict[tuple[str, object], float] = {}
    _human_wait_expired: set[tuple[str, object]] = set()
    # Input-only reports per session not yet handed to the stream of a server that
    # accepts them. They hold the idle watchdog, as their messages did.
    _undelivered_input_reports: dict[str, list[_JsonObject]] = {}

    def _wake_input_report_delivery() -> None:
        """Make each open session stream deliver its held input-only reports."""
        for session_id in list(_undelivered_input_reports):
            queue = _session_event_queues.get(session_id)
            if queue is not None:
                bounded_put(
                    queue,
                    _INPUT_REPORTS_READY,
                    cap=EVENT_QUEUE_CAP,
                    what="event queue",
                    session_id=session_id,
                )

    def _record_native_pane_status(
        session_id: str, status: str, blocked_on: object = None, *, inferred: object = False
    ) -> None:
        """Record a native session's status edge, ending a dialog wait it leaves.

        A reason inferred from the pane, such as a hidden input box, does not show
        that the turn stopped, so an inferred ``running`` edge leaves the dialog
        record as it was.
        """
        _native_pane_status[session_id] = status
        if status in ("idle", "failed") and session_id in _compaction_stopped_turns:
            # Watcher-only idles (Claude sends no Stop hook on interrupt) must
            # reopen too; run after the caller's adjacent registry update.
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().call_soon(
                    _resume_native_compaction_if_settled, session_id
                )
        if inferred is True and status == "running":
            return
        reason = (
            blocked_on
            if status == "running" and isinstance(blocked_on, str) and blocked_on
            else None
        )
        current = _native_dialog_waits.get(session_id)
        if (current[0] if current is not None else None) == reason:
            return
        _forget_dialog_wait(session_id)
        if reason is not None:
            _native_dialog_waits[session_id] = (reason, next(_dialog_serials))

    def _forget_native_pane_status(session_id: str) -> None:
        """Drop a native session's status record and any dialog wait."""
        _native_pane_status.pop(session_id, None)
        _forwarder_turn_open.discard(session_id)
        _forget_dialog_wait(session_id)

    def _forget_dialog_wait(session_id: str) -> None:
        dialog = _native_dialog_waits.pop(session_id, None)
        if dialog is None:
            return
        _human_wait_since.pop((session_id, dialog), None)
        _human_wait_expired.discard((session_id, dialog))

    def _expire_prompt_wait(session_id: str, waiter: asyncio.Task[None], waited_s: float) -> None:
        """Stop waiting on an unanswered prompt; report each queued message as not sent.

        The runner accepted these messages (``202 buffered``) but holds them only in
        memory, so letting it idle out would lose them silently. Each one becomes an
        input-only undelivered ``response.failed`` (see
        :func:`_prompt_wait_expired_failure`), which the server records with the
        message, so the person sees it was not sent and can send it again. The
        reports stay with the runner, holding the watchdog, until a session
        stream of a server that accepts them takes them.
        """
        if _claude_prompt_waiters.get(session_id) is not waiter or session_id in _active_turns:
            return
        queued = list(_session_message_buffers.get(session_id, ()))
        _cancel_claude_prompt_waiter(session_id)
        _logger.info(
            "session %s has waited on a human for %.0fs; reporting %d queued message(s) "
            "as not delivered",
            session_id,
            waited_s,
            len(queued),
            extra={"session_id": session_id},
        )
        if queued:
            _undelivered_input_reports.setdefault(session_id, []).extend(
                _prompt_wait_expired_failure(body) for body in queued
            )
            _wake_input_report_delivery()

    def _human_wait_holds(session_ids: set[str], approval_waits: dict[str, list[str]]) -> bool:
        """Whether a session parked on a human still holds the idle watchdog open.

        A native dialog nobody answers is not agent work: a turn parked on it, a
        permission hook parked on its verdict, or a queued-message prompt
        waiter behind it. Each such wait holds the runner for at most
        ``_human_wait_hold_s`` from the first check on the event loop that sees
        it; ``0`` keeps the old unbounded hold. A wait ends where its state
        changes, not on a later check, since nothing checks while a turn runs:
        the next status edge ends a dialog, and a dialog serial, waiter task or
        hook marker identifies each wait, so a new one starts fresh. Checks from
        another thread (the parent-death killer) only read this bookkeeping. An
        expired prompt waiter holds until the loop has reported its queued
        messages as not delivered, and indefinitely if the server cannot take
        those reports (no ``accepts_input_only_failures``).

        :param session_ids: Sessions the runner currently tracks.
        :param approval_waits: Fresh permission-hook marker names per session.
        :returns: ``True`` while any human wait is inside its hold.
        """
        episodes: set[tuple[str, object]] = set(_claude_prompt_waiters.items())
        for session_id in session_ids:
            dialog = _native_dialog_waits.get(session_id)
            if dialog is not None and is_native_harness(_session_harness_name(session_id)):
                episodes.add((session_id, dialog))
        episodes.update(
            (session_id, marker)
            for session_id, markers in approval_waits.items()
            for marker in markers
        )
        on_loop = _on_event_loop()
        if on_loop:
            for episode in _human_wait_since.keys() - episodes:
                del _human_wait_since[episode]
            _human_wait_expired.intersection_update(episodes)
        now = time.monotonic()
        held = False
        for episode in episodes:
            since = _human_wait_since.get(episode)
            if since is None:
                if on_loop:
                    _human_wait_since[episode] = now
                held = True
                continue
            waited_s = now - since
            if _human_wait_hold_s <= 0 or waited_s < _human_wait_hold_s:
                held = True
                continue
            session_id, identity = episode
            if isinstance(identity, asyncio.Task):
                held = True
                if not _server_accepts_input_only_failures:
                    # An older server would end the parked turn on these reports and
                    # could not recover their content: keep the messages queued.
                    continue
                with contextlib.suppress(RuntimeError):
                    identity.get_loop().call_soon_threadsafe(
                        _expire_prompt_wait, session_id, identity, waited_s
                    )
            elif on_loop and episode not in _human_wait_expired:
                _human_wait_expired.add(episode)
                _logger.info(
                    "session %s has waited on a human for %.0fs; no longer holding the "
                    "runner open",
                    session_id,
                    waited_s,
                    extra={"session_id": session_id},
                )
        return held

    def _has_active_work(*, include_pane_activity: bool = True) -> bool:
        if _session_compact_dispatching:
            return True
        if _active_turns:
            return True
        if _undelivered_input_reports:
            return True
        if _has_live_async_tasks(_session_async_tasks):
            return True
        for timers in _session_timers.values():
            for timer_task in timers.values():
                if not timer_task.done():
                    return True
        if pending_approvals.has_any_pending():
            return True
        session_ids = set(_session_start_cache) | set(_session_agent_ids)
        # Permission hooks parked on a verdict, per native pane's session.
        approval_waits: dict[str, list[str]] = {}
        # Terminal ensure can start native work before any harness or web turn.
        # Read current resources so deleting a terminal also retires this pin.
        terminals = resource_registry.terminal_registry
        if terminals is not None:
            from omnigent.harnesses.claude_native.bridge import fresh_approval_wait_markers

            for session_id, name, _ in terminals.native_panes():
                if not is_native_harness(
                    resource_registry.terminal_resource_role(
                        session_id, terminal_resource_id(name, "main")
                    )
                ):
                    continue
                session_ids.add(session_id)
                if session_id in _sessions_with_background_shell:
                    return True
                if _native_pane_shows_live_work(
                    terminals, session_id, name, include_pane_activity=include_pane_activity
                ):
                    return True
                if markers := fresh_approval_wait_markers(session_id):
                    approval_waits[session_id] = markers
        if process_manager is not None and any(
            process_manager.has_active_turn(session_id) for session_id in session_ids
        ):
            return True
        # A turn parked on a permission hook waits on a human, not on agent work.
        if any(
            session_id not in approval_waits and _native_turn_in_flight(session_id)
            for session_id in session_ids
        ):
            return True
        return _human_wait_holds(session_ids, approval_waits)

    def _native_turn_in_flight(session_id: str) -> bool:
        """Whether a native terminal still reports this session's turn as in flight.

        Native delivery returns once the prompt is typed, so the terminal's own
        status edges decide when the turn settles. SDK turns are already covered
        by ``_active_turns`` and need not publish a closing edge.
        """
        if _native_pane_status.get(session_id) not in _IN_FLIGHT_SESSION_STATUSES:
            return False
        if session_id in _native_dialog_waits:
            return False
        return is_native_harness(_session_harness_name(session_id))

    app.state.has_active_work = _has_active_work
    # A turn the server would fail if the runner stayed away past its grace.
    app.state.turn_in_flight = lambda: (
        bool(_active_turns)
        or any(_native_turn_in_flight(session_id) for session_id in list(_native_pane_status))
    )
    # Agent work only, for keeping a managed sandbox awake: a native pane's recent
    # input or output also comes from someone just viewing it. A prompt typed into
    # the pane still counts once the harness reports its turn in flight.
    app.state.has_sandbox_work = lambda: _has_active_work(include_pane_activity=False)

    def _drain_session_streams() -> None:
        # Close sentinels are plain puts: the cap must never drop one.
        for queue in list(_session_event_queues.values()):
            queue.put_nowait(None)

    app.state.drain_session_streams = _drain_session_streams

    # Monotonic time of the newest published agent-work event, so a turn that
    # starts and ends between two busy checks still counts. ``session.*`` events
    # (status edges, plain-shell output, resource changes) are notifications, and
    # a tunnel reconnect republishes every status, so they are left out.
    _last_event_published_at: list[float | None] = [None]
    app.state.last_event_published_at = lambda: _last_event_published_at[0]

    def _publish_event(session_id: str, event: Mapping[str, object]) -> None:
        from omnigent.runtime import pending_elicitations

        event_body = cast(_JsonObject, event)
        pending_elicitations.record_publish(session_id, event_body)
        if not str(event_body.get("type", "")).startswith("session."):
            _last_event_published_at[0] = time.monotonic()
        queue = _session_event_queues.get(session_id)
        if queue is None:
            queue = asyncio.Queue()
            _session_event_queues[session_id] = queue
        bounded_put(
            queue, event_body, cap=EVENT_QUEUE_CAP, what="event queue", session_id=session_id
        )
        if event_body.get("type") == "session.status":
            _status_value = event_body.get("status")
            if isinstance(_status_value, str):
                _record_native_pane_status(
                    session_id,
                    _status_value,
                    event_body.get("blocked_on"),
                    inferred=event_body.get("inferred"),
                )
        _fan_out_child_delta_to_parent(session_id, event_body)

    def _child_preview_from_status(
        session_id: str,
        *,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> str | None:
        if latest_assistant_text is not None:
            reply_source = latest_assistant_text
        elif allow_history_preview_fallback:
            reply_source = _extract_last_assistant_text(session_id)
        else:
            return None
        reply = reply_source.strip()
        if not reply:
            return None
        return _truncate_child_preview(reply)

    def _child_status_body(
        session_id: str,
        meta: _ChildParentMeta,
        status: str | None,
        *,
        error: dict[str, str] | None = None,
        include_error: bool = False,
    ) -> _JsonObject:
        busy = status in ("running", "waiting")
        child: _JsonObject = {
            "id": session_id,
            "title": meta.title,
            "tool": meta.tool,
            "session_name": meta.session_name,
            "busy": busy,
            "current_task_status": _session_status_to_task_status(status),
        }
        if include_error:
            child["last_task_error"] = error
        return child

    def _child_error_from_status_event(
        status: str | None,
        event: _JsonObject,
    ) -> dict[str, str] | None:
        if status != "failed":
            return None
        raw_error = event.get("error")
        if not isinstance(raw_error, dict):
            return None
        raw_code = raw_error.get("code")
        raw_message = raw_error.get("message")
        if not isinstance(raw_code, str) or not isinstance(raw_message, str):
            return None
        if not raw_code or not raw_message:
            return None
        return {"code": raw_code, "message": raw_message}

    def _build_child_status_update(
        session_id: str,
        meta: _ChildParentMeta,
        status: str | None,
        *,
        error: dict[str, str] | None = None,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> _JsonObject | None:
        if status in ("running", "waiting"):
            mark_subagent_work_started(session_id)
        # A trailing pane-idle edge must not turn a failed or aborted task
        # into success. A new running/waiting edge clears the terminal outcome.
        if status == "idle" and meta.last_task_status in ("failed", "cancelled"):
            return None
        busy = status in ("running", "waiting")
        task_status = _session_status_to_task_status(status)
        error_signature = (error["code"], error["message"]) if error is not None else None
        include_error = status in ("running", "waiting") or error is not None
        if (
            meta.last_busy == busy
            and meta.last_task_status == task_status
            and meta.last_error == error_signature
        ):
            return None
        meta.last_busy = busy
        meta.last_task_status = task_status
        meta.last_error = error_signature
        child = _child_status_body(
            session_id,
            meta,
            status,
            error=error,
            include_error=include_error,
        )
        if not busy:
            preview = _child_preview_from_status(
                session_id,
                latest_assistant_text=latest_assistant_text,
                allow_history_preview_fallback=allow_history_preview_fallback,
            )
            if preview is not None:
                child["last_message_preview"] = preview
        return {
            "type": "session.child_session.updated",
            "conversation_id": meta.parent_id,
            "child_session_id": session_id,
            "child": child,
        }

    def _fan_out_child_delta_to_parent(
        session_id: str,
        event: _JsonObject,
        *,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> None:
        meta = _child_session_parents.get(session_id)
        if meta is None:
            return
        evt_type = event.get("type")
        if evt_type == "session.status":
            raw_status = event.get("status")
            status = raw_status if isinstance(raw_status, str) else None
            child_update = _build_child_status_update(
                session_id,
                meta,
                status,
                error=_child_error_from_status_event(status, event),
                latest_assistant_text=latest_assistant_text,
                allow_history_preview_fallback=allow_history_preview_fallback,
            )
            if child_update is not None:
                _publish_event(meta.parent_id, child_update)

    if resource_registry is None:
        resource_registry = SessionResourceRegistry(
            terminal_registry=terminal_registry,
            runner_workspace=runner_workspace,
            per_session_workspace=per_session_workspace,
        )
    app.state.session_resource_registry = resource_registry

    def _session_turn_running(session_id: str) -> bool:
        """Whether this runner is running the session's turn, including a terminal-typed one."""
        assert resource_registry is not None
        return session_id in _active_turns or resource_registry.session_turn_is_active(session_id)

    def _publish_terminal_activity(session_id: str, terminal_id: str) -> None:
        if process_manager is not None:
            process_manager.note_activity(session_id)
        _publish_event(
            session_id,
            {
                "type": "session.terminal.activity",
                "session_id": session_id,
                "terminal_id": terminal_id,
            },
        )

    resource_registry.set_terminal_activity_publisher(_publish_terminal_activity)

    def _publish_session_status(
        session_id: str,
        status: str,
        blocked_on: str | None = None,
        *,
        failure_detail: str | None = None,
        inferred: bool = False,
    ) -> None:
        background_agents: list[dict[str, object]] = []
        wire_status = status
        if status == "waiting":
            # Claude's background-agent hold. A server that may predate
            # ``waiting`` gets ``idle``: the turn ended, and ``running`` would
            # hold every follow-up behind Steer. An unknown version is treated
            # the same way, since a pre-0.3.0 server 500s its session reads on
            # ``waiting``. Current servers always name their version in the
            # session-init envelope, so only a legacy server whose probe failed
            # lands here.
            if _server_version is None or not _version_supports_waiting_status(_server_version):
                wire_status = "idle"
            else:
                background_agents = resource_registry.session_background_agents(session_id)
        event: dict[str, object] = {"type": "session.status", "status": wire_status}
        if background_agents:
            event["background_agents"] = background_agents
        if status == "failed":
            # A lost terminal hook may still leave a cause in the program-status report.
            event["error"] = {
                "code": "native_failure_detail_unavailable",
                "message": (
                    "The native agent reported an error, but its failure details did not "
                    "arrive. Open the terminal to inspect the error before retrying."
                ),
            }
            if failure_detail:
                from omnigent.harnesses.claude_native.bridge import program_status_turn_error
                from omnigent.harnesses.claude_native.failure_telemetry import (
                    claude_failure_context,
                )

                raw_context: dict[str, object] = {
                    **claude_failure_context({}, error_text=failure_detail),
                    "failure_source": "claude_program_status",
                    "detail_source": "program_status_error",
                }
                # An API error envelope decodes to its cause; the raw report is only the fallback.
                raw_context.setdefault("native_error_message", failure_detail)
                context = normalize_failure_context(raw_context)
                detail = context.get("native_error_message")
                if isinstance(detail, str):
                    code, message = program_status_turn_error(detail)
                    event["error"] = {"code": code, "message": message}
                    event["failure_context"] = context
        if blocked_on is not None:
            event["blocked_on"] = blocked_on
        if inferred:
            event["inferred"] = True
        _publish_event(session_id, event)
        if wire_status != status:
            # Only the server's copy is downgraded: the agent still works in
            # this pane, so the runner keeps counting the session as busy.
            _record_native_pane_status(session_id, status, blocked_on, inferred=inferred)

    resource_registry.set_session_status_publisher(
        _publish_session_status,
        accepts_inferred_status=lambda: _server_accepts_inferred_status,
    )
    resource_registry.set_session_failure_publisher(
        lambda session_id, detail: _publish_session_status(
            session_id, "failed", failure_detail=detail
        )
    )

    # A session event over HTTP, so a server that predates the flag answers
    # "Unknown event type" instead of relaying it into its public stream.
    background_reports = BackgroundWorkReporter(
        lambda *args, **kwargs: server_client.post(*args, **kwargs)
    )

    def _publish_session_background(session_id: str, running: bool) -> None:
        if running:
            _sessions_with_background_shell.add(session_id)
        else:
            _sessions_with_background_shell.discard(session_id)
            _background_shell_pane_hold_since.pop(session_id, None)
        background_reports.report(session_id, running)

    resource_registry.set_session_background_publisher(_publish_session_background)

    def _format_terminal_command_for_failure(event: TerminalExitEvent) -> str:
        if event.command is None:
            return "unknown"
        if event.args_count is None or event.args_count == 0:
            return event.command
        noun = "arg" if event.args_count == 1 else "args"
        return (
            f"{event.command} ({event.args_count} {noun}; "
            "argv omitted because terminal args may contain secrets)"
        )

    def _format_required_terminal_exit_output(
        event: TerminalExitEvent, diagnosis: FailureDiagnosis | None
    ) -> str:
        command = _format_terminal_command_for_failure(event)
        cwd = event.cwd or "unknown"
        parts: list[str] = []
        if diagnosis is not None:
            # Lead with the human interpretation so the failure reads clearly
            # even before the raw diagnostics block.
            parts.extend([diagnosis.title, "", diagnosis.cause])
            if diagnosis.remediation:
                parts.extend(["", f"Try this: {diagnosis.remediation}"])
        else:
            parts.append(
                "Required terminal exited unexpectedly; the session runtime is no longer "
                "available."
            )
        exited_with = (
            f" (exited with status {event.exit_status})" if event.exit_status is not None else ""
        )
        parts.extend(
            [
                "",
                "Terminal diagnostics:",
                f"terminal: {event.terminal_name}:{event.session_key}",
                f"command: {command}{exited_with}",
                f"cwd: {cwd}",
            ]
        )
        if event.last_output:
            parts.extend(["", "Last captured terminal output:", event.last_output])
        else:
            parts.extend(
                [
                    "",
                    "Last captured terminal output: unavailable. The process exited before "
                    "Omnigent captured a pane snapshot.",
                ]
            )
        return "\n".join(parts)

    def _build_delivery_timeout_error(event: TerminalExitEvent) -> dict[str, Any]:
        """Build the failure for a pane the delivery timeout closed.

        Stands in for the turn's own readiness error when releasing the harness
        severs its stream first. The executor reports that error as a
        ``RuntimeError`` with ``undelivered`` set, since nothing reached the
        pane; the same shape keeps both readings of one failure together and
        lets the server keep the queued message.

        :param event: The exit of the pane Omnigent closed.
        """
        terminal = _TERMINAL_DISPLAY_NAMES.get(event.terminal_name, event.terminal_name)
        message = (
            f"{terminal} terminal did not become ready before the message delivery timed "
            "out, so Omnigent closed it and the message was not delivered. Relaunch the "
            "terminal to continue this conversation."
        )
        if event.last_output:
            message = f"{message}\n\nLast captured terminal output:\n{event.last_output}"
        return {"code": "RuntimeError", "message": message, "undelivered": True}

    def _build_required_terminal_error(
        event: TerminalExitEvent, diagnosis: FailureDiagnosis | None
    ) -> dict[str, Any]:
        """Build the structured ``session.status`` error for a required-terminal exit.

        Always carries ``code`` + a fully-composed ``message`` (back-compat: the
        REPL and older clients render it verbatim). When the failure is
        recognized, also carries ``title`` / ``cause`` / ``remediation`` so the
        web UI can render a friendly card instead of the raw enum + blob.

        :param event: The required terminal's exit event.
        :param diagnosis: The exit's :func:`classify_terminal_failure` result.
        """
        message = _format_required_terminal_exit_output(event, diagnosis)
        # A diagnosis with its own code (e.g. the host process limit) names the cause.
        code = (diagnosis.error_code if diagnosis else None) or "required_terminal_exited"
        error: dict[str, Any] = {"code": code, "message": message}
        if diagnosis is not None:
            error["title"] = diagnosis.title
            error["cause"] = diagnosis.cause
            if diagnosis.remediation:
                error["remediation"] = diagnosis.remediation
        return error

    def _live_terminal_pane_snapshot(conv_id: str) -> str | None:
        """Return the first captured pane text among the conversation's terminals.

        Serves failures that strike while terminals are still alive (e.g. a
        harness stream drop): the required-terminal *exit* diagnostics never
        fire, yet what is on the pane right now is often the most actionable
        context available (a CLI parked at a trust prompt, an auth error, ...).
        """
        registry = resource_registry.terminal_registry if resource_registry else None
        if registry is None:
            return None
        for entry in registry.list_for_conversation(conv_id):
            try:
                pane = trim_terminal_output(entry.instance.last_pane_text())
            except Exception:
                _logger.exception(
                    "Failed to read terminal pane diagnostics for %s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                continue
            if pane:
                return pane
        return None

    def _harness_stream_failure_message(conv_id: str, exc: BaseException) -> str:
        """Compose the user-facing message for a harness stream failure.

        Leads with the real transport cause (which otherwise reaches only the
        runner log) and attaches the live pane snapshot as a ``Last captured
        terminal output:`` block, which the web UI renders as diagnostics.
        """
        # httpx raises several transport errors with no message at all
        # (``ReadError()``), which left the whole diagnostic as the bare
        # sentence. Fall back to the exception type so the message always names
        # which transport failure ended the stream.
        cause = str(exc).strip() or type(exc).__name__
        message = f"Harness stream connection error: {cause}"
        pane = _live_terminal_pane_snapshot(conv_id)
        if pane:
            message = f"{message}\n\nLast captured terminal output:\n{pane}"
        return message

    def _terminal_exit_still_owns_session(
        event: TerminalExitEvent, turn_epoch: int | None
    ) -> bool:
        registry = resource_registry.terminal_registry
        current = (
            registry.get(event.session_id, event.terminal_name, event.session_key)
            if registry is not None
            else None
        )
        return _turn_bind_epoch.get(event.session_id) == turn_epoch and (
            current is None or current.diagnostic_id == event.terminal_instance_id
        )

    def _release_required_terminal_session(
        event: TerminalExitEvent, *, grace_s: float = _TERMINAL_EXIT_RELEASE_GRACE_S
    ) -> None:
        if process_manager is None:
            return
        session_id = event.session_id
        expected_client = process_manager.registered_client(session_id)
        turn_epoch = _turn_bind_epoch.get(session_id)

        def _still_owns_session() -> bool:
            return _terminal_exit_still_owns_session(event, turn_epoch)

        async def _release() -> None:
            # Let a live turn stream converge first (bounded): the harness's own
            # failure event may already be on the wire, and releasing now would
            # sever the stream carrying it.
            deadline = time.monotonic() + grace_s
            while session_id in _live_response_id and time.monotonic() < deadline:
                if not _still_owns_session():
                    return
                await asyncio.sleep(0.05)
            if not _still_owns_session():
                return
            try:
                await process_manager.release(
                    session_id,
                    expected_client=expected_client,
                    can_release=_still_owns_session,
                )
            except Exception:
                _logger.exception(
                    "Failed to release harness subprocess after required terminal exit: "
                    "session=%s",
                    session_id,
                    extra={"session_id": session_id},
                )

        task = asyncio.create_task(
            _release(),
            name=f"required-terminal-release:{session_id}",
        )
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)

    def _publish_terminal_exit(event: TerminalExitEvent) -> None:
        _publish_event(
            event.session_id,
            {
                "type": "session.resource.deleted",
                "resource_id": event.terminal_id,
                "resource_type": "terminal",
                "session_id": event.session_id,
            },
        )
        # Auxiliary terminals do not own the session control plane. In
        # particular, losing Codex's streamable TUI must not cancel an active
        # app-server turn; the native-terminal ensure path can recreate it.
        if event.lifecycle != TerminalLifecycle.REQUIRED:
            return

        exit_turn_epoch = _turn_bind_epoch.get(event.session_id)
        exited_app_server = _native_runtime._AUTO_CODEX_APP_SERVERS.get(event.session_id)

        def _exit_still_owns_runtime() -> bool:
            return (
                _terminal_exit_still_owns_session(event, exit_turn_epoch)
                and _native_runtime._AUTO_CODEX_APP_SERVERS.get(event.session_id)
                is exited_app_server
            )

        async def _teardown_after_exit() -> None:
            if not _exit_still_owns_runtime():
                return
            await _cancel_session_compaction(event.session_id)
            if not event.expected_close and _exit_still_owns_runtime():
                await _native_runtime.teardown_codex_native_app_server(event.session_id)

        _teardown_task = asyncio.create_task(_teardown_after_exit())
        _teardown_task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(_teardown_task)

        # Omnigent killed this pane after a delivery timeout. The turn's own
        # error is the failure; a terminal-exit failure would be a second one.
        if event.expected_close:
            _logger.info(
                "required terminal %s closed by its turn's delivery timeout; "
                "the turn reports that error: session=%s",
                event.terminal_name,
                event.session_id,
                extra={"session_id": event.session_id},
            )
            # Should the release still sever the stream before that error lands,
            # the drop reports this closed pane and its output, not the transport.
            _required_terminal_exit_errors[event.session_id] = _build_delivery_timeout_error(event)
            _release_required_terminal_session(event, grace_s=_EXPECTED_CLOSE_RELEASE_GRACE_S)
            return

        # A dead required terminal cannot still be working a turn.
        _forget_native_pane_status(event.session_id)

        # A claude /exit or /quit prints this banner and exits 0. Printing it
        # can flip the idle memo back to "running" before pane death, so treat
        # a banner exit as a clean stop rather than a failure.
        if (event.terminal_name in ("qwen", "antigravity") and event.session_key == "main") or (
            event.exit_status == 0
            and event.terminal_name == "claude"
            and event.last_output is not None
            and _CLAUDE_VOLUNTARY_EXIT_MARKER in event.last_output
        ):
            # Releasing the harness can sever this response's stream after its clean exit.
            _required_terminal_exit_errors.pop(event.session_id, None)
            _clean_terminal_exit_responses[event.session_id] = _live_response_id.get(
                event.session_id
            )
            _publish_event(event.session_id, {"type": "session.status", "status": "idle"})
            _release_required_terminal_session(event)
            return

        # The finished turn's background agent died with the pane. Nothing else
        # ends the server's ``waiting`` (or clears its agent list), so settle it
        # here; a replacement pane owns the session's status instead.
        if event.session_was_waiting:
            _required_terminal_exit_errors.pop(event.session_id, None)
            if _terminal_exit_still_owns_session(event, exit_turn_epoch):
                _clean_terminal_exit_responses[event.session_id] = _live_response_id.get(
                    event.session_id
                )
                _publish_event(event.session_id, {"type": "session.status", "status": "idle"})
            _release_required_terminal_session(event)
            return

        # Record the exit before release severs its stream, preserving the cause.
        diagnosis = classify_terminal_failure(
            command=event.command,
            exit_status=event.exit_status,
            output=event.last_output,
            exit_signal=event.exit_signal,
            process_start_refused=event.process_start_refused,
        )
        if diagnosis is None and event.closed_outside_omnigent:
            diagnosis = TERMINAL_CLOSED_OUTSIDE_OMNIGENT
        error = _build_required_terminal_error(event, diagnosis)
        _required_terminal_exit_errors[event.session_id] = error

        if event.session_was_idle:
            _release_required_terminal_session(event)
            return

        if _shutting_down.is_set():
            # tmux died with this runner's process group on a stop signal, not
            # a crash; the server settles the turn from the dropped tunnel.
            _logger.info(
                "required terminal %s exited for %s while the runner is shutting down; "
                "not failing the turn",
                event.terminal_name,
                event.session_id,
                extra={"session_id": event.session_id},
            )
            _release_required_terminal_session(event)
            return

        exit_log = debug_event("required_terminal_exited", session_id=event.session_id)
        exit_log["attributes"] = {
            **{
                key: value
                for key, value in event.lifecycle_context.items()
                if key not in {"event_name", "session_id", "turn_id", "user_id"}
            },
            "terminal_id": event.terminal_id,
            "terminal_instance_id": event.terminal_instance_id,
            "terminal_name": event.terminal_name,
            "terminal_exit_status": event.exit_status,
            "runner_shutting_down": _shutting_down.is_set(),
            "error_code": error["code"],
            # An unrecognized exit is the harness CLI dying under the runner.
            "error_category": (diagnosis.category if diagnosis else ErrorCategory.RUNNER).value,
            "error_impact": ErrorImpact.BLOCKING.value,
        }
        _logger.error(
            "required terminal %s exited; failing turn for %s: %s",
            event.terminal_name,
            event.session_id,
            error.get("message"),
            extra=exit_log,
        )
        _publish_event(
            event.session_id,
            {
                "type": "session.status",
                "status": "failed",
                "error": error,
            },
        )
        # The turn is over (its terminal exited), so drop any interrupt still
        # pending for it — otherwise its stale grace timer, or a reused child's
        # next idle consuming that pending record, could mis-settle a later
        # dispatch on this session.
        _native_interrupt_runner.clear_pending_interrupt(event.session_id)
        _mark_subagent_terminal_and_wake(
            event.session_id,
            status="failed",
            output=error["message"],
        )
        _release_required_terminal_session(event)

    resource_registry.set_terminal_exit_publisher(_publish_terminal_exit)

    from omnigent.runtime.filesystem_registry import (
        FilesystemRegistry,
        create_filesystem_registry,
        detect_git_root,
    )

    if runner_workspace is not None:
        filesystem_registry = create_filesystem_registry(watch_path=runner_workspace)
        filesystem_registry.start()
    else:
        filesystem_registry = None
    app.state.filesystem_registry = filesystem_registry

    _session_fs_registries: dict[str, FilesystemRegistry] = {}
    # Roots whose search registry stays warm; bounded so distinct generated
    # workspaces cannot accumulate for the runner's lifetime.
    _search_fs_registries: OrderedDict[str, FilesystemRegistry] = OrderedDict()
    _search_registry_cache_size = 8

    def _search_registry_for_root(root: Path) -> FilesystemRegistry:
        """Registry rooted at *root*, the tree a search actually walks.

        The session registry watches the session's stored workspace (or the
        runner's), which is not necessarily the environment root the search
        walks — runner-managed sessions get a generated per-session workspace
        no other registry covers. The repository root is re-detected on every
        call, so a repository created or removed mid-session — including one
        nested at the workspace root inside an outer repository — is read on
        the next search. The registry is never started: startup
        runs ``git update-index`` inside the repository, and a repository at a
        generated workspace root may be the agent's own. Search needs only
        the anchored index read.

        :param root: Absolute directory the search walks.
        :returns: A registry whose workspace root is *root*.
        """
        key = str(root)
        registry = _search_fs_registries.get(key)
        if registry is None or registry.git_root != detect_git_root(root):
            registry = create_filesystem_registry(watch_path=root)
            _search_fs_registries[key] = registry
            while len(_search_fs_registries) > _search_registry_cache_size:
                _search_fs_registries.popitem(last=False)
        _search_fs_registries.move_to_end(key)
        return registry

    _turn_automation_delegation: dict[str, bool] = {}

    def _factory_role_automation(session_id: str) -> bool:
        """Prefer the current dispatch over the initialization snapshot."""
        snapshot = _session_snapshot_cache.get(session_id)
        return _turn_automation_delegation.get(
            session_id, snapshot is not None and snapshot.factory_role_automation
        )

    async def _session_snapshot(session_id: str, *, fresh: bool = False) -> _SessionSnapshot:
        """Return the session's server snapshot, cached after the first good read.

        :param session_id: Session to read, e.g. ``"conv_child"``.
        :param fresh: Re-read even when cached; a failed re-read keeps the cache.
        :returns: The snapshot; ``ok`` is ``False`` when the read failed.
        """
        cached = _session_snapshot_cache.get(session_id)
        if cached is not None and not fresh:
            return cached
        lock = _session_snapshot_locks.setdefault(session_id, asyncio.Lock())
        generation = _session_cache_generation(session_id)
        async with lock:
            cached = _session_snapshot_cache.get(session_id)
            if cached is not None and not fresh:
                return cached
            status_code: int | None = None
            created_at: float | None = None
            workspace: str | None = None
            agent_id: str | None = None
            sub_agent_name: str | None = None
            parent_session_id: str | None = None
            agent_name: str | None = None
            wrapper_label: str | None = None
            harness: str | None = None
            parent_owned = False
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{session_id}", params=_SESSION_METADATA_PARAMS
                )
                status_code = resp.status_code
                if resp.status_code == 200:
                    body = resp.json()
                    raw_created = body.get("created_at")
                    if raw_created is not None:
                        created_at = float(raw_created)
                    workspace = body.get("workspace")
                    raw_agent_id = body.get("agent_id")
                    if isinstance(raw_agent_id, str) and raw_agent_id:
                        agent_id = raw_agent_id
                    raw_sub_agent = body.get("sub_agent_name")
                    if isinstance(raw_sub_agent, str) and raw_sub_agent:
                        sub_agent_name = raw_sub_agent
                    raw_parent = body.get("parent_session_id")
                    if isinstance(raw_parent, str) and raw_parent:
                        parent_session_id = raw_parent
                    raw_agent_name = body.get("agent_name")
                    if isinstance(raw_agent_name, str) and raw_agent_name:
                        agent_name = raw_agent_name
                    wrapper_label = wrapper_label_from_labels(body.get("labels"))
                    parent_owned = is_parent_owned_subagent_labels(body.get("labels"))
                    raw_harness = body.get("harness")
                    if isinstance(raw_harness, str) and raw_harness != "auto":
                        harness = raw_harness
            except Exception:  # noqa: BLE001 — best-effort; created_at falls back to wall time
                pass
            snapshot = _SessionSnapshot(
                ok=status_code == 200,
                status_code=status_code,
                created_at=created_at if created_at is not None else time.time(),
                workspace=workspace,
                agent_id=agent_id,
                sub_agent_name=sub_agent_name,
                parent_session_id=parent_session_id,
                agent_name=agent_name,
                wrapper_label=wrapper_label,
                harness=harness,
                parent_owned=parent_owned,
                factory_role_automation=_factory_role_automation(session_id),
            )
            if snapshot.ok and snapshot.agent_id is not None:
                if _session_cache_generation_is_current(session_id, generation):
                    _session_snapshot_cache[session_id] = snapshot
            return snapshot

    async def _discard_refused_spec_workdir(session_id: str, parent_entry: object) -> None:
        """Remove the parent bundle extracted only for a refused sub-agent lookup."""
        workdir = _resolved_spec_workdir(parent_entry)
        if (
            workdir is None
            or spec_workdir_discard is None
            # Raw reads: an entry still cached, even one about to be evicted, keeps its files.
            or parent_entry is dict.get(_session_spec_cache, session_id)
            or parent_entry is dict.get(_session_root_spec_cache, session_id)
        ):
            return
        await spec_workdir_discard(session_id, Path(workdir))

    async def _reject_unresolved_sub_agent(
        session_id: str,
        sub_agent_name: str,
        parent_entry: object,
        *,
        generation: int | None = None,
        agent_revision: str | None = None,
    ) -> None:
        """
        Refuse a sub-agent name the parent spec does not declare.

        A native/ACP transcript mirror is exempt: its name is a display name
        and it keeps resolving through its owner's spec. Only a snapshot read
        after the miss decides, since a mirror's labels can land after an
        earlier snapshot was cached.

        :param session_id: The child session, e.g. ``"conv_child"``.
        :param sub_agent_name: The name that missed, e.g. ``"renamed_worker"``.
        :param parent_entry: The parent spec entry that was searched.
        :param generation: Session cache generation the lookup started under;
            a refusal is remembered only while it is current.
        :param agent_revision: The revision the request carries; defaults to
            the session's last known revision.
        :raises OmnigentError: ``SUB_AGENT_UNRESOLVED`` for a session the
            server reports is not a mirror; ``_SubAgentMetadataUnavailableError``
            (retryable) when its metadata cannot be read.
        """
        if generation is None:
            generation = _session_cache_generation(session_id)
        snapshot = _session_snapshot_cache.get(session_id)
        if snapshot is None or not snapshot.parent_owned:
            snapshot = await _session_snapshot(session_id, fresh=True)
        if snapshot.ok and snapshot.parent_owned:
            return
        await _discard_refused_spec_workdir(session_id, parent_entry)
        # A 200 whose body could not be parsed carries no agent identity either.
        if not snapshot.ok or snapshot.agent_id is None:
            raise _SubAgentMetadataUnavailableError(
                session_id, sub_agent_name, snapshot.status_code
            )
        error = _sub_agent_unresolved_error(session_id, sub_agent_name, parent_entry)
        # A parent cached for this session before the refusal must not serve it.
        _evict_session_spec(session_id)
        if _session_cache_generation_is_current(session_id, generation):
            _session_sub_agent_refusals[session_id] = _SubAgentRefusal(
                sub_agent_name=sub_agent_name,
                agent_id=snapshot.agent_id,
                agent_revision=agent_revision or _session_agent_revisions.get(session_id),
                message=error.message,
            )
        raise error

    async def _reuse_sub_agent_refusal(session_id: str) -> None:
        """
        Raise a remembered refusal again, after one fresh session read.

        The read lets mirror labels that landed later, or a changed name or
        agent binding, retire the refusal; the bundle is fetched again then.

        :param session_id: A session with a remembered refusal.
        :raises OmnigentError: The remembered ``SUB_AGENT_UNRESOLVED``, or
            ``_SubAgentMetadataUnavailableError`` when the read fails.
        """
        refusal = _session_sub_agent_refusals.get(session_id)
        if refusal is None:
            return
        snapshot = await _session_snapshot(session_id, fresh=True)
        if not snapshot.ok or snapshot.agent_id is None:
            raise _SubAgentMetadataUnavailableError(
                session_id, refusal.sub_agent_name, snapshot.status_code
            )
        current_name = snapshot.sub_agent_name or _session_sub_agent_names.get(session_id)
        if (
            snapshot.parent_owned
            or current_name != refusal.sub_agent_name
            or snapshot.agent_id != refusal.agent_id
        ):
            _session_sub_agent_refusals.pop(session_id, None)
            return
        raise refusal.error()

    def _sub_agent_init_failure(
        session_id: str, sub_agent_name: str | None, exc: OmnigentError
    ) -> JSONResponse | None:
        """Session-init response for a refused or undecidable sub-agent, else ``None``."""
        if exc.code == ErrorCode.SUB_AGENT_UNRESOLVED or isinstance(
            exc, _SubAgentMetadataUnavailableError
        ):
            # Keep the server's name so later turns decide this child too, even
            # while its metadata stays unreadable.
            if sub_agent_name:
                _session_sub_agent_names[session_id] = sub_agent_name
                _session_spec_cache.drop_if_stale(session_id)
        if exc.code == ErrorCode.SUB_AGENT_UNRESOLVED:
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": exc.code, "detail": exc.message},
            )
        if isinstance(exc, _SubAgentMetadataUnavailableError):
            # Mirror status unknown: a retry can still succeed.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "spec_resolver_failed",
                    "detail": _spec_resolve_error_detail(exc),
                },
            )
        return None

    async def _session_workspace_value(session_id: str) -> str | None:
        if session_id not in _session_workspace_cache:
            generation = _session_cache_generation(session_id)
            snapshot = await _session_snapshot(session_id)
            # A failed fetch carries no workspace. Memoizing its ``None``
            # would pin the session to the global workspace for its lifetime.
            if not snapshot.ok:
                return None
            if _session_cache_generation_is_current(session_id, generation):
                _session_workspace_cache[session_id] = snapshot.workspace
        return _session_workspace_cache.get(session_id)

    async def _fetch_session_legacy_fields(
        session_id: str,
    ) -> tuple[str | None, list[str] | None]:
        """One uncached session GET for a legacy (no-envelope) init.

        Returns ``model_override`` (mutable, so never cached) and the launch args, ``None``
        when the read failed.
        """
        model_override: str | None = None
        launch_args: list[str] | None = None
        try:
            resp = await server_client.get(
                f"/v1/sessions/{session_id}", params=_SESSION_METADATA_PARAMS
            )
            if resp.status_code == 200:
                body = resp.json()
                raw_model = body.get("model_override")
                if isinstance(raw_model, str) and raw_model:
                    model_override = raw_model
                raw_args = body.get("terminal_launch_args")
                if raw_args is None:
                    launch_args = []
                elif isinstance(raw_args, list) and all(isinstance(arg, str) for arg in raw_args):
                    launch_args = raw_args
                # Unreadable args stay None, so a Genie session asks rather than runs unflagged.
            else:
                _logger.warning(
                    "legacy init fields for %s: session GET returned HTTP %s; a model-pinned "
                    "first turn may respawn, and a Genie session asks for approval",
                    session_id,
                    resp.status_code,
                )
        except Exception:
            _logger.warning(
                "legacy init fields for %s failed; a model-pinned first turn may respawn, "
                "and a Genie session asks for approval",
                session_id,
                exc_info=True,
            )
        return model_override, launch_args

    async def _fetch_session_model_override(session_id: str) -> str | None:
        """The persisted ``/model`` override, read on a legacy (no-envelope) init."""
        return (await _fetch_session_legacy_fields(session_id))[0]

    def _turn_genie_mode(session_id: str, body: Mapping[str, Any]) -> str:
        """The Genie permission mode a turn runs in: the one it names, else the session's.

        :param session_id: The session the turn belongs to.
        :param body: The turn's body; the server names the mode in ``genie_permission_mode``.
        :returns: A Genie mode; Ask for approval for a session this runner never initialized.
        """
        named = body.get("genie_permission_mode")
        if isinstance(named, str) and named in PERMISSION_LAUNCH_ARGS["genie"]:
            _session_genie_modes[session_id] = named
            return named
        return _session_genie_modes.get(session_id, GENIE_UNKNOWN_PERMISSION_MODE)

    async def _session_explicit_workspace(
        session_id: str,
    ) -> Path | UnknownSessionWorkspace | None:
        """
        The session's own server-stored workspace.

        :returns: The workspace, ``None`` when the session has none, or
            ``UNKNOWN_SESSION_WORKSPACE`` when its metadata could not be read.
        """
        from omnigent.runner.tool_dispatch import UNKNOWN_SESSION_WORKSPACE

        workspace = await _session_workspace_value(session_id)
        if workspace and workspace.strip():
            return Path(workspace.strip()).expanduser().resolve()
        # A successful read is cached, even an empty one; an uncached session's
        # metadata was unreadable (or superseded mid-read), so its boundary is unknown.
        if session_id not in _session_workspace_cache:
            return UNKNOWN_SESSION_WORKSPACE
        return None

    async def _session_runtime_cwd(session_id: str) -> Path | None:
        explicit = await _session_explicit_workspace(session_id)
        if isinstance(explicit, Path):
            return explicit
        return runner_workspace.resolve() if runner_workspace is not None else None

    async def _load_legacy_session_init_context() -> _SessionInitContext:
        await _get_server_version(server_client)
        return _SessionInitContext(envelope=None)

    def _load_envelope_session_init_context(
        envelope: RunnerSessionInitEnvelope,
        *,
        session_id: str,
        agent_id: str,
        factory_role_automation: bool = False,
    ) -> _SessionInitContext:
        from omnigent.runner.session_init_protocol import validate_runner_inference_config

        if envelope.session_id != session_id or envelope.agent_id != agent_id:
            raise ValueError("session initialization envelope identity mismatch")
        validate_runner_inference_config(envelope.snapshot.inference_config)

        global _server_version, _server_accepts_inferred_status
        global _server_accepts_input_only_failures
        _server_version = envelope.server_version
        set_remote_routing_available(envelope.smart_routing_available)
        set_remote_child_questions_available(envelope.child_questions_to_parent)
        _server_accepts_inferred_status = envelope.accepts_inferred_status
        _server_accepts_input_only_failures = envelope.accepts_input_only_failures
        if _server_accepts_input_only_failures:
            _wake_input_report_delivery()
        snapshot = envelope.snapshot
        _session_snapshot_cache[session_id] = _SessionSnapshot(
            ok=True,
            status_code=200,
            created_at=float(snapshot.created_at),
            workspace=snapshot.workspace,
            agent_id=agent_id,
            sub_agent_name=envelope.sub_agent_name,
            parent_session_id=snapshot.parent_session_id,
            wrapper_label=wrapper_label_from_labels(snapshot.labels),
            harness=snapshot.harness_override,
            parent_owned=is_parent_owned_subagent_labels(snapshot.labels),
            factory_role_automation=factory_role_automation,
        )
        _session_start_cache[session_id] = float(snapshot.created_at)
        _session_workspace_cache[session_id] = snapshot.workspace
        if envelope.sub_agent_name:
            _session_sub_agent_names[session_id] = envelope.sub_agent_name
        if snapshot.reasoning_effort:
            _session_reasoning_effort[session_id] = snapshot.reasoning_effort
        _session_init_envelopes[session_id] = (time.monotonic(), envelope)
        # Save the session's instructions so that every launch after this one adds them.
        # An empty string clears the saved text; a message without the field keeps it.
        remember_session_instructions(
            session_id, envelope.session_instructions, envelope.session_update_instructions
        )
        remember_sdk_session_instructions(
            session_id,
            envelope.sdk_session_instructions,
            session_instructions=envelope.session_instructions,
        )
        remember_session_skills(session_id, envelope.session_skills)
        return _SessionInitContext(envelope=envelope)

    def _fresh_session_init_envelope(session_id: str) -> RunnerSessionInitEnvelope | None:
        cached = _session_init_envelopes.get(session_id)
        if cached is None:
            return None
        cached_at, envelope = cached
        if time.monotonic() - cached_at <= _SESSION_INIT_ENVELOPE_TTL_SECONDS:
            return envelope
        _session_init_envelopes.pop(session_id, None)
        return None

    async def _rebind_claude_bridge(session_id: str, bridge_id: str) -> None:
        """Point a session's cached init labels and harness at its new Claude bridge.

        :param session_id: Session whose terminal launch moved its bridge dir.
        :param bridge_id: The bridge id the new pane was launched under.
        """
        from omnigent.harnesses.claude_native.bridge import BRIDGE_ID_LABEL_KEY

        cached = _session_init_envelopes.get(session_id)
        if cached is not None:
            cached[1].snapshot.labels[BRIDGE_ID_LABEL_KEY] = bridge_id
        # The next turn respawns the harness with the new bridge dir.
        if process_manager is not None:
            await process_manager.release(session_id)

    async def _load_session_init_context(
        body: _JsonObject,
        *,
        session_id: str,
        agent_id: str,
    ) -> _SessionInitContext:
        envelope = parse_runner_session_init_envelope(body)
        _turn_automation_delegation.pop(session_id, None)
        if envelope is None:
            set_remote_child_questions_available(None)
            if os.environ.get("OMNIGENT_INFERENCE_CONFIG"):
                from omnigent.runner.session_init_protocol import validate_runner_inference_config

                validate_runner_inference_config(None)
            return await _load_legacy_session_init_context()
        body_sub_agent = body.get("sub_agent_name")
        if envelope.sub_agent_name != (
            body_sub_agent if isinstance(body_sub_agent, str) else None
        ):
            raise ValueError("session initialization envelope sub-agent mismatch")
        context = _load_envelope_session_init_context(
            envelope,
            session_id=session_id,
            agent_id=agent_id,
            factory_role_automation=body.get(FACTORY_ROLE_AUTOMATION_KEY) is True,
        )
        from omnigent.runner.chrome_browser_agent_routing import (
            apply_host_chrome_answer,
            record_chrome_browser_answer,
        )

        # Validated: an off answer stops the watches and any action still setting up.
        await apply_host_chrome_answer(server_client, envelope.chrome_browser_agent_tools)
        record_chrome_browser_answer(server_client, envelope.chrome_browser)
        return context

    async def _resolve_session_fs_registry(
        session_id: str,
    ) -> FilesystemRegistry | None:
        if session_id in _session_fs_registries:
            return _session_fs_registries[session_id]

        session_workspace = await _session_workspace_value(session_id)
        if session_workspace is None:
            return filesystem_registry

        session_ws_path = Path(session_workspace).resolve()
        runner_ws_resolved = runner_workspace.resolve() if runner_workspace is not None else None
        if runner_ws_resolved is not None and session_ws_path == runner_ws_resolved:
            return filesystem_registry

        registry = create_filesystem_registry(watch_path=session_ws_path)
        registry.start()
        _session_fs_registries[session_id] = registry
        return registry

    from omnigent.entities.environment_filesystem import (
        ResourceError,
    )
    from omnigent.runner.policy import AgentStartPolicyError

    @app.exception_handler(AgentStartPolicyError)
    async def _handle_agent_start_policy_error(
        request: Request,
        exc: AgentStartPolicyError,
    ) -> JSONResponse:
        del request
        return _agent_start_policy_failure(exc)

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(
        request: Request,
        exc: ValueError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_input",
                    "message": str(exc),
                },
            },
        )

    @app.exception_handler(ResourceError)
    async def _handle_resource_error(
        request: Request,
        exc: ResourceError,
    ) -> JSONResponse:
        del request
        from omnigent.entities.environment_filesystem import (
            DirectoryNotEmpty,
            FilesystemPathNotFound,
            FileTooLarge,
            InvalidPath,
            PathUnreachable,
            PermissionDenied,
            UnsupportedMediaType,
        )

        status = 500
        error: dict[str, object] = {"code": exc.code, "message": exc.message}
        if isinstance(exc, FilesystemPathNotFound):
            status = 404
        elif isinstance(exc, PathUnreachable):
            # 403, not 400: the path is well-formed, the caller just may not
            # see it. Carries the reachable roots so a UI can say what IS
            # available without a second round trip.
            status = 403
            error["reachable_roots"] = exc.reachable_roots
        elif isinstance(exc, PermissionDenied):
            status = 403
        elif isinstance(exc, InvalidPath):
            status = 400
        elif isinstance(exc, DirectoryNotEmpty):
            status = 409
        elif isinstance(exc, FileTooLarge):
            status = 413
        elif isinstance(exc, UnsupportedMediaType):
            status = 415
        return JSONResponse(
            status_code=status,
            content={"error": error},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/v1/sessions/{conversation_id}/background-title",
        response_model=BackgroundSessionTitleResponse,
    )
    async def generate_background_session_title(
        conversation_id: str,
        body: BackgroundSessionTitleRequest,
    ) -> BackgroundSessionTitleResponse | JSONResponse:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": "Background titles require a HarnessProcessManager.",
                },
            )

        sub_agent_name = body.sub_agent_name or await _recover_sub_agent_name(conversation_id)
        resolver_agent_id = body.agent_id or _session_agent_ids.get(conversation_id)
        resolver_cwd = await _session_runtime_cwd(conversation_id)
        decide_sub_agent_miss = functools.partial(
            _reject_unresolved_sub_agent,
            generation=_session_cache_generation(conversation_id),
        )
        try:
            effective_harness, spawn_env = await _resolve_harness_config(
                resource_registry=resource_registry,
                agent_id=resolver_agent_id,
                spec_resolver=spec_resolver,
                session_id=conversation_id,
                model_override=body.model_override,
                harness_override=body.harness_override,
                sub_agent_name=sub_agent_name,
                cwd=resolver_cwd,
                on_unresolved_sub_agent=decide_sub_agent_miss,
            )
            generator_spec = generator_spec_for_harness(effective_harness)
            if generator_spec is None:
                return BackgroundSessionTitleResponse(status="unsupported")
            resolver_harness = generator_spec.resolver_harness or effective_harness
            if resolver_harness != effective_harness:
                resolved_harness, spawn_env = await _resolve_harness_config(
                    resource_registry=resource_registry,
                    agent_id=resolver_agent_id,
                    spec_resolver=spec_resolver,
                    session_id=conversation_id,
                    model_override=body.model_override,
                    harness_override=resolver_harness,
                    sub_agent_name=sub_agent_name,
                    cwd=resolver_cwd,
                    on_unresolved_sub_agent=decide_sub_agent_miss,
                )
                if resolved_harness != resolver_harness:
                    return BackgroundSessionTitleResponse(status="unsupported")
        except (httpx.HTTPError, RuntimeError, _SubAgentMetadataUnavailableError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "spec_resolver_failed",
                    "detail": _spec_resolve_error_detail(exc),
                },
            )

        context = BackgroundTitleContext(
            prompt=body.prompt[:BACKGROUND_TITLE_MAX_PROMPT_CHARS],
            harness=effective_harness,
            spawn_env={
                **(spawn_env or {}),
                **resource_registry.client_surface_env(conversation_id),
            },
            process_manager=process_manager,
            cwd=resolver_cwd,
            model_override=body.model_override,
            session_spec=_unwrap_spec_entry(_session_spec_cache.get(conversation_id)),
            additional_instructions=body.additional_instructions,
        )
        try:
            title = await run_background_title(context)
        except TimeoutError:
            return JSONResponse(
                status_code=504,
                content={
                    "error": "title_harness_timeout",
                    "detail": "Harness title generation timed out.",
                },
            )
        except BackgroundTitleHarnessError as exc:
            return JSONResponse(
                status_code=502,
                content={"error": "title_harness_failed", "detail": str(exc)},
            )
        except (ImportError, OSError, RuntimeError) as exc:
            return JSONResponse(
                status_code=502,
                content={
                    "error": "title_harness_failed",
                    "detail": _client_safe_error_detail(exc, context="title harness"),
                },
            )

        if title is None:
            return JSONResponse(
                status_code=502,
                content={
                    "error": "title_harness_failed",
                    "detail": "Harness title generation returned no text.",
                },
            )
        return BackgroundSessionTitleResponse(
            status="generated",
            title=" ".join(title.split()),
        )

    async def _initialize_session(body: _JsonObject) -> JSONResponse:
        from omnigent.runner.session_init_protocol import RunnerInferenceConfigMismatch

        raw_id = body.get("session_id")
        set_current_session_id(raw_id if isinstance(raw_id, str) else None)
        _logger.info(
            "Runner session initialization started",
            extra=debug_event("runner_session_init_started", stage="session_init"),
        )
        if process_manager is None:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=501,
                    error_code="not_implemented",
                ),
            )
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": ("Runner POST /v1/sessions needs a HarnessProcessManager."),
                },
            )
        session_id = body.get("session_id")
        agent_id = body.get("agent_id")
        if not session_id or not agent_id:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=400,
                    error_code="invalid_request",
                ),
            )
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": ("'session_id' and 'agent_id' required."),
                },
            )
        session_id = cast(str, session_id)
        agent_id = cast(str, agent_id)
        initial_turn_epoch = _turn_bind_epoch.get(session_id)
        initial_native_activity = resource_registry.session_activity_epoch(session_id)
        initially_active = _session_turn_running(session_id)
        runtime_restarted = session_id not in _initialized_runtimes

        # Captured before init's first await: the legacy (no-envelope) context
        # load below probes the server's version over the network, so a reset
        # landing anywhere in init — including that probe — must fence the
        # memoizing writes at the end of init.
        spec_cache_generation = _session_cache_generation(session_id)
        # Only a session's first spec load adopts init's revision; caches a turn
        # already built must still be rebuilt when a turn's revision differs.
        adopts_init_revision = not (
            session_id in _session_spec_cache
            or session_id in _session_root_spec_cache
            or session_id in _session_agent_revisions
        )

        try:
            init_context = await _load_session_init_context(
                body,
                session_id=session_id,
                agent_id=agent_id,
            )
            init_revision = (
                init_context.envelope.agent_revision if init_context.envelope is not None else None
            )
            refusal = _session_sub_agent_refusals.get(session_id)
            if refusal is not None and init_revision and init_revision != refusal.agent_revision:
                # The bundle changed since the refusal, e.g. the child was declared again.
                _session_sub_agent_refusals.pop(session_id, None)
        except RunnerInferenceConfigMismatch:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "inference_config_mismatch",
                    "detail": (
                        "This runner has a different saved provider configuration; "
                        "launch a new runner."
                    ),
                },
            )
        except ValueError:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=400,
                    error_code="invalid_request",
                ),
            )
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "Invalid session initialization envelope.",
                },
            )

        # Stamp the session's Smart Routing class before anything reads it: the
        # spawn env is rebuilt on every harness respawn, long after this
        # envelope is gone, and on the codex family the class decides whether
        # the session gets the extended model catalog and the spawn-routing
        # endpoint at all.
        _routing_class = init_context.routing_class
        remember_session_routing_class(session_id, _routing_class)
        from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY

        surface_labels = init_context.labels or {}
        resource_registry.set_client_surface(
            session_id, surface_labels.get(CLIENT_SURFACE_LABEL_KEY)
        )
        resource_registry.set_execution_source(
            session_id,
            init_context.envelope.execution_source if init_context.envelope is not None else None,
        )
        # An automation's run, or a session it launched.
        resource_registry.set_scheduled_task_id(
            session_id,
            surface_labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
            or surface_labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY),
        )
        if init_context.envelope is not None and _note_session_harness_override(
            session_id, init_context.envelope.snapshot.harness_override
        ):
            spec_cache_generation += 1

        # A legacy (no-envelope) init reads the session's args just before it spawns, so a
        # refused init costs no extra session read. Until then its mode isn't known.
        genie_mode = (
            genie_session_permission_mode(init_context.envelope.snapshot.terminal_launch_args)
            if init_context.envelope is not None
            else GENIE_UNKNOWN_PERMISSION_MODE
        )
        _session_genie_modes[session_id] = genie_mode
        spec: AgentSpec | None = None
        spec_entry: _SpecEntry | None = None
        if spec_resolver is not None:
            try:
                spec_entry = await spec_resolver(agent_id, session_id)
            except OmnigentError as exc:
                failure = _sub_agent_init_failure(
                    session_id, cast(str | None, body.get("sub_agent_name")), exc
                )
                if failure is None:
                    raise
                return failure
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                _logger.error(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=503,
                        error_code="spec_resolver_failed",
                    ),
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "spec_resolver_failed",
                        "detail": _spec_resolve_error_detail(exc),
                    },
                )
        if spec_entry is not None:
            spec = _unwrap_spec_entry(spec_entry)
            raw_sub_agent_name = body.get("sub_agent_name")
            _sa_name_assign = cast(str | None, raw_sub_agent_name)
            # A sub-agent's bundle assets live under its own directory; keeping
            # the parent's workdir would load the parent's skills and local
            # tools into the child.
            if _sa_name_assign:
                _sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                    spec_entry, _sa_name_assign
                )
                if _sub_entry is None:
                    try:
                        await _reject_unresolved_sub_agent(
                            session_id,
                            _sa_name_assign,
                            spec_entry,
                            generation=spec_cache_generation,
                            agent_revision=init_revision,
                        )
                    except OmnigentError as exc:
                        failure = _sub_agent_init_failure(session_id, _sa_name_assign, exc)
                        if failure is None:
                            raise
                        return failure
                    _session_sub_agent_resolved[session_id] = False
                else:
                    spec_entry = _sub_entry
                    spec = _unwrap_resolved_spec(_sub_entry)
                    _session_sub_agent_resolved[session_id] = True
            # The session's override outranks the spec: resolving from the spec
            # alone made init spawn a harness the turns never ask for, evicting
            # the override's live subprocess (entries are keyed by conversation).
            raw_harness = (
                _session_harness_overrides.get(session_id)
                or spec.executor.config.get("harness")
                or spec.executor.type
            )
            harness_name = canonicalize_harness(raw_harness) or raw_harness

            from omnigent.inner.sandbox import HarnessSandboxValidationError
            from omnigent.runner.policy import AgentStartPolicyError

            try:
                spec = await _apply_agent_start_gate(spec, harness_name)
            except AgentStartPolicyError as exc:
                # The gate raises without logging; this is the single record of
                # the failure. exc_info keeps any underlying policy traceback.
                _logger.error(
                    "Runner session initialization failed",
                    exc_info=True,
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=403,
                        error_code="agent_start_policy_unevaluable",
                        policy_name=exc.policy_name,
                        reason=exc.reason,
                    ),
                )
                return _agent_start_policy_failure(exc)
            spec_entry = _rewrap_like(spec_entry, spec, _resolved_spec_workdir(spec_entry))
            await _ensure_session_subagent_router(
                session_id,
                harness_name,
                server_client=server_client,
                routing_class=_routing_class,
            )
            # Seed the initial spawn with the persisted /model override so a
            # model-pinned session's first turn doesn't force a wasteful
            # model-switch respawn. Current servers ship the override in the
            # init envelope (read fresh each init); legacy (no-envelope) servers
            # fall back to a one-shot uncached GET, which also reads the launch
            # args for the Genie mode. Both sources are read fresh so a later
            # /model switch can't reseed a stale model. Native harnesses no-op
            # (_build_spawn_env_from_spec guards on env=None).
            if init_context.envelope is not None:
                _model_override = init_context.envelope.snapshot.model_override
            else:
                _model_override, legacy_launch_args = await _fetch_session_legacy_fields(
                    session_id
                )
                # Args that couldn't be read leave the mode unknown, so a Genie session asks.
                if legacy_launch_args is not None:
                    genie_mode = genie_session_permission_mode(legacy_launch_args)
                    _session_genie_modes[session_id] = genie_mode
            try:
                spawn_env = _build_spawn_env_from_spec(
                    spec,
                    raw_harness,
                    workdir=_resolved_spec_workdir(spec_entry),
                    cwd=await _session_runtime_cwd(session_id),
                    session_id=session_id,
                    model_override=_model_override,
                    genie_permission_mode=genie_mode,
                    resource_registry=resource_registry,
                )
            except (OmnigentError, HarnessSandboxValidationError) as exc:
                policy_error = exc.__cause__ if isinstance(exc, OmnigentError) else exc
                error_code = (
                    exc.code if isinstance(exc, OmnigentError) else ErrorCode.INVALID_INPUT
                )
                error = {
                    "code": error_code,
                    "message": (
                        _client_safe_error_detail(exc, context="harness sandbox validation")
                        if isinstance(policy_error, HarnessSandboxValidationError)
                        else str(exc)
                    ),
                }
                # The relay also needs the failure when init precedes the first turn.
                _publish_turn_status(session_id, "failed", error=error)
                if isinstance(policy_error, HarnessSandboxValidationError):
                    return JSONResponse(
                        status_code=exc.http_status if isinstance(exc, OmnigentError) else 400,
                        content={"error": error, "detail": error["message"]},
                    )
                raise
            if spawn_env is None:
                spawn_env = await _resolve_native_spawn_env(
                    harness_name,
                    session_id,
                    server_client=server_client,
                    optional_labels=init_context.labels,
                )
            # An agent-cache reset acknowledged while init awaited retired
            # this entry; skip the memoization so the reset wins. Init still
            # runs on what it resolved — the next spec read re-resolves.
            if _session_cache_generation_is_current(session_id, spec_cache_generation):
                _session_spec_cache[session_id] = spec_entry
                _session_spec_start_harness[session_id] = (spec_entry, harness_name)
                _session_spec_sub_agent[session_id] = (spec_entry, _sa_name_assign or None)
                # The server read this revision before the runner fetched the spec,
                # so the cached spec is at least as new as the revision recorded.
                if adopts_init_revision and init_revision:
                    _session_agent_revisions.setdefault(session_id, init_revision)
        else:
            if spec_resolver is not None:
                # spec_resolver was configured but returned no spec for this
                # agent_id. Return a clear 400 rather than silently proceeding
                # with the test-only harness and leaving the session in a
                # broken/unrunnable state.
                _logger.error(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=400,
                        error_code="no_agent_spec",
                    ),
                )
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "no_agent_spec",
                        "detail": (
                            f"No agent spec found for agent_id={agent_id!r}. "
                            "Ensure the agent is registered before creating a session."
                        ),
                    },
                )
            harness_name = "runner-test-default"
            spawn_env = None

        try:
            await process_manager.get_client(
                session_id,
                harness_name,
                env=spawn_env,
            )
        except RuntimeError as exc:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=503,
                    error_code="harness_spawn_failed",
                ),
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "harness_spawn_failed",
                    "detail": _client_safe_error_detail(exc, context="harness spawn"),
                },
            )

        _session_start_cache.setdefault(session_id, time.time())
        # Keep the binding and cached spec in the same generation; an older
        # initialization must not restore the superseded agent after a reset.
        if _session_cache_generation_is_current(session_id, spec_cache_generation):
            _session_agent_ids[session_id] = agent_id
        else:
            # The reset that fenced this binding ran before init registered
            # the harness, so it could not release the subprocess spawned
            # above with the superseded spec's environment baked in. With
            # the binding left absent, the next turn's prior-binding teardown
            # would skip release too, and a new agent sharing the harness and
            # model would silently reuse the stale process. Release it now so
            # the next turn respawns from the freshly resolved spec.
            _logger.info(
                "session init raced an agent-cache reset; releasing the "
                "harness spawned from the superseded spec",
                extra={"session_id": session_id},
            )
            # Conditional on idleness (the reaper's guard): a consumer that
            # touched or is mid-turn on the shared entry after this cutoff is
            # never torn down out from under it; the entry init itself just
            # registered predates the cutoff and is released.
            await process_manager.release(session_id, only_if_idle_cutoff=time.monotonic())
        if session_id not in _session_event_queues:
            _session_event_queues[session_id] = asyncio.Queue()
        if session_id not in _session_inboxes:
            _session_inboxes[session_id] = asyncio.Queue()
        # A fresh queue can mean a fresh runner process rather than a fresh
        # session: re-queue results the previous process never drained. Start
        # the durable server scan now, but overlap it with terminal creation;
        # sys_read_inbox uses the same locked helper if a turn races the scan.
        _deliver_retained_subagent_results(session_id)
        _subagent_recovery_task = _start_subagent_recovery(session_id)
        if session_id not in _session_async_tasks:
            _session_async_tasks[session_id] = {}
        raw_sub_agent_name = body.get("sub_agent_name")
        _sa_name = cast(str | None, raw_sub_agent_name)
        if _sa_name:
            _session_sub_agent_names[session_id] = _sa_name

        terminal_ready: bool | None = None

        _native_agent = native_coding_agent_for_harness(harness_name)
        if _native_agent is not None:
            # Each native harness contributes only its launch parameters here;
            # a single _launch_native_terminal call at the end runs them. The
            # 8 uniform harnesses differ only in their lock dict and whether
            # they pass an agent-spec resolver; the 3 special harnesses
            # (claude/codex/antigravity) add a pre_launch check and, for
            # claude/codex, a build_context enrichment. All wire the comment
            # relay (pi/opencode route their policy hook through it).
            _launch_locks = _native_terminal_ensure_locks[_native_agent.key]
            _launch_ctx = NativeLaunchContext(
                session_id=session_id,
                resource_registry=resource_registry,
                publish_event=_publish_event,
                server_client=server_client,
                event_dispatcher=getattr(app.state, "runner_event_dispatcher", None),
                ensure_comment_relay=_ensure_comment_relay_started,
                rebind_bridge=_rebind_claude_bridge,
            )
            _launch_pre: Callable[[bool], Awaitable[PreLaunchResult]] | None = None
            _launch_build: (
                Callable[[NativeLaunchContext], Awaitable[NativeLaunchContext]] | None
            ) = None
            _launch_resolve_spec: (
                Callable[[], Awaitable[AgentSpec | ResolvedSpec | None]] | None
            ) = None
            _codex_transfer_inbound = False
            _claude_transfer_inbound = False
            _antigravity_transfer_inbound = False

            if harness_name == "claude-native":

                async def _claude_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    nonlocal _claude_transfer_inbound
                    # Mirror the inline arm exactly: a rebuild (agent switch) tears
                    # the stale terminal down, but the transfer-inbound check still
                    # runs on the resulting terminal-absent state and, if a sibling
                    # session's terminal is rotating in, wins over create. So the
                    # combined rebuild+inbound case is teardown + wait-for-transfer,
                    # NOT teardown + fresh create (which would race the rotation).
                    wants_rebuild = has_terminal and await _claude_native_session_wants_rebuild(
                        server_client, session_id, init_context.envelope
                    )
                    if wants_rebuild:
                        _logger.info(
                            "Claude terminal stale after agent switch; tearing it down to "
                            "rebuild from current items: session=%s",
                            session_id,
                            extra={"session_id": session_id},
                        )
                    # The inline arm ran the transfer check whenever the terminal was
                    # (or just became, via rebuild) absent. Return force_recreate and
                    # skip together: the shell tears down first (rebuild), then honors
                    # skip (inbound) — so rebuild+inbound is teardown + wait-for-transfer.
                    inbound = False
                    if not has_terminal or wants_rebuild:
                        inbound = await _claude_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                            session_labels=init_context.labels,
                        )
                        _claude_transfer_inbound = inbound
                        _logger.info(
                            "Claude terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                    return PreLaunchResult(force_recreate=wants_rebuild, skip=inbound)

                async def _claude_build_context(ctx: NativeLaunchContext) -> NativeLaunchContext:
                    bundle_dir: Path | None = None
                    agent_name: str | None = None
                    skills_filter: str | list[str] = "all"
                    try:
                        spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        spec = None
                        _logger.info(
                            "Claude terminal spec resolution failed; continuing without "
                            "bundle skills: session=%s",
                            session_id,
                            extra={"session_id": session_id},
                        )
                    if spec is not None:
                        entry = _session_spec_cache.get(session_id)
                        bundle_dir = _resolved_spec_workdir(entry) if entry is not None else None
                        agent_name = getattr(spec, "name", None)
                        skills_filter = getattr(spec, "skills_filter", "all")
                    _logger.info(
                        "Claude terminal auto-create inputs resolved: session=%s "
                        "bundle_dir=%s agent_name=%s skills_filter=%s",
                        session_id,
                        bundle_dir,
                        agent_name,
                        skills_filter,
                        extra={"session_id": session_id},
                    )
                    if bundle_dir is not None:
                        (
                            workflows_enabled,
                            session_triggers_enabled,
                        ) = await server_orchestrator_skills_enabled(server_client)
                        _ensure_orchestrator_skills_in_bundle(
                            bundle_dir,
                            spec,
                            workflows_enabled=workflows_enabled,
                            session_triggers_enabled=session_triggers_enabled,
                            session_skills=latest_session_skills(session_id),
                        )
                    return dataclasses.replace(
                        ctx,
                        bundle_dir=bundle_dir,
                        agent_name=agent_name,
                        agent_spec=spec,
                        skills_filter=skills_filter,
                        session_init=init_context.envelope,
                        auth_token_factory=auth_token_factory,
                        resolve_launch_config=lambda: _resolve_session_claude_launch_config(
                            session_id
                        ),
                        record_launch_config=_record_session_claude_launch_config,
                    )

                _launch_pre = _claude_pre_launch
                _launch_build = _claude_build_context

            elif harness_name == "codex-native":

                async def _codex_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    nonlocal _codex_transfer_inbound
                    needs = (
                        init_context.envelope is not None
                        or await _codex_session_needs_runner_terminal(server_client, session_id)
                    )
                    if not has_terminal:
                        inbound = await _codex_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                            session_labels=init_context.labels,
                        )
                        _logger.info(
                            "Codex terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                        if inbound:
                            _codex_transfer_inbound = True
                            return PreLaunchResult(skip=True)
                    if not needs and not has_terminal:
                        _logger.info(
                            "Skipping codex terminal auto-create for %s; session "
                            "snapshot was not available.",
                            session_id,
                        )
                    return PreLaunchResult(needs_terminal=needs)

                async def _codex_build_context(ctx: NativeLaunchContext) -> NativeLaunchContext:
                    bundle_dir: Path | None = None
                    skills_filter: str | list[str] = "all"
                    try:
                        spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        spec = None
                    if spec is not None:
                        entry = _session_spec_cache.get(session_id)
                        bundle_dir = _resolved_spec_workdir(entry) if entry is not None else None
                        skills_filter = getattr(spec, "skills_filter", "all")
                    if bundle_dir is not None and spec is not None:
                        (
                            workflows_enabled,
                            session_triggers_enabled,
                        ) = await server_orchestrator_skills_enabled(server_client)
                        _ensure_orchestrator_skills_in_bundle(
                            bundle_dir,
                            spec,
                            workflows_enabled=workflows_enabled,
                            session_triggers_enabled=session_triggers_enabled,
                            session_skills=latest_session_skills(session_id),
                        )
                    # Preserve the inline arm's use of the outer spec_entry (not the
                    # locally-resolved spec) as agent_spec.
                    return dataclasses.replace(
                        ctx,
                        bundle_dir=bundle_dir,
                        skills_filter=skills_filter,
                        agent_spec=spec_entry,
                        session_init=init_context.envelope,
                    )

                _launch_pre = _codex_pre_launch
                _launch_build = _codex_build_context

            elif harness_name == "antigravity-native":

                async def _antigravity_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    nonlocal _antigravity_transfer_inbound
                    needs = (
                        await _session_payload_for_host_spawn_check(server_client, session_id)
                    ) is not None
                    if not has_terminal:
                        inbound = await _antigravity_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                        )
                        _logger.info(
                            "Antigravity terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                        if inbound:
                            _antigravity_transfer_inbound = True
                            return PreLaunchResult(skip=True)
                    if not needs:
                        _logger.info(
                            "Skipping antigravity terminal auto-create for %s; session "
                            "snapshot was not available.",
                            session_id,
                        )
                    return PreLaunchResult(needs_terminal=needs)

                _launch_pre = _antigravity_pre_launch

                async def _antigravity_resolve_spec() -> AgentSpec | None:
                    return await _native_runtime._antigravity_startup_agent_spec(
                        session_id, _resolve_session_agent_spec_or_none
                    )

                _launch_resolve_spec = _antigravity_resolve_spec

            elif harness_name == "pi-native":
                # pi resolves its spec unwrapped — a resolution error surfaces as
                # a terminal-start error (the resolver does not swallow it).
                _launch_resolve_spec = lambda: _resolve_session_agent_spec(session_id)  # noqa: E731
            elif harness_name in (
                "cursor-native",
                "opencode-native",
                "kimi-native",
                "devin-native",
                "goose-native",
                "hermes-native",
                "kiro-native",
                "qwen-native",
            ):
                _launch_resolve_spec = lambda: _resolve_session_agent_spec_or_none(  # noqa: E731
                    session_id
                )

            _launch_result = await _launch_native_terminal(
                harness_name,
                _launch_ctx,
                ensure_locks=_launch_locks,
                pre_launch=_launch_pre,
                build_context=_launch_build,
                resolve_agent_spec=_launch_resolve_spec,
            )
            # Only claude reported terminal_ready in the create-session response.
            if harness_name == "claude-native":
                terminal_ready = _launch_result

                # Start the loopback relay now instead of at the first
                # web-dispatched turn: a prompt typed directly in the TUI
                # fires policy hooks immediately, and without the relay every
                # hook falls back to a Python spawn + WAN round trip. In the
                # background so session create doesn't wait on it — hooks
                # that beat it use that same fallback.
                async def _start_claude_relay_early() -> None:
                    try:
                        if _claude_transfer_inbound:
                            await _start_claude_relay_for_inbound_transfer(
                                session_id,
                                server_client=server_client,
                                session_labels=init_context.labels,
                                ensure_comment_relay=_ensure_comment_relay_started,
                            )
                        else:
                            await _ensure_comment_relay_started(
                                session_id, session_labels=init_context.labels
                            )
                    except Exception:
                        _logger.exception(
                            "Failed to pre-start comment relay for %s",
                            session_id,
                            extra={"session_id": session_id},
                        )

                with scheduled_run_scope(None, session_id=session_id):
                    _relay_task = asyncio.create_task(
                        _start_claude_relay_early(),
                        name=f"claude-comment-relay:{session_id}",
                    )
                _relay_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(_relay_task)
            elif _antigravity_transfer_inbound:
                _schedule_antigravity_relay_for_inbound_transfer(
                    session_id,
                    server_client=server_client,
                    session_labels=init_context.labels,
                    ensure_comment_relay=_ensure_comment_relay_started,
                    terminal_registry=resource_registry.terminal_registry,
                    background_tasks=_background_tasks,
                )
            elif _codex_transfer_inbound:

                async def _start_codex_relay_early() -> None:
                    try:
                        await _start_codex_relay_for_inbound_transfer(
                            session_id,
                            server_client=server_client,
                            session_labels=init_context.labels,
                            ensure_comment_relay=_ensure_comment_relay_started,
                        )
                    except Exception:
                        _logger.exception(
                            "Failed to start the comment relay for transferred session %s",
                            session_id,
                            extra={"session_id": session_id},
                        )

                # In the background for the same reason as the Claude relay above.
                with scheduled_run_scope(None, session_id=session_id):
                    _relay_task = asyncio.create_task(
                        _start_codex_relay_early(),
                        name=f"codex-comment-relay:{session_id}",
                    )
                _relay_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(_relay_task)

        if (
            spec is not None
            and hosts_repl_terminal(harness_name)
            and not _sa_name
            and resource_registry.terminal_registry is not None
        ):
            _repl_lock = _repl_terminal_ensure_locks.setdefault(session_id, asyncio.Lock())
            async with _repl_lock:
                _tr = resource_registry.terminal_registry
                _has_repl_terminal = (
                    _tr.get(session_id, _REPL_TERMINAL_NAME, _REPL_TERMINAL_SESSION_KEY)
                    is not None
                )
                if not _has_repl_terminal:
                    _publish_terminal_pending(_publish_event, session_id, True)
                    try:
                        repl_agent_spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        repl_agent_spec = None
                    try:
                        await _auto_create_repl_terminal(
                            session_id,
                            resource_registry,
                            _publish_event,
                            server_client=server_client,
                            agent_spec=repl_agent_spec,
                        )
                    except Exception:
                        _logger.exception(
                            "Failed to auto-create omnigent REPL terminal for %s",
                            session_id,
                        )
                    finally:
                        _publish_terminal_pending(_publish_event, session_id, False)

        # Preserve the initialization contract: undrained child results are
        # recovered before POST /sessions returns. The scan no longer delays
        # native terminal registration because it ran concurrently above.
        await asyncio.shield(_subagent_recovery_task)

        # Crash recovery (Step 8.5 Scenario A): if the session
        # has existing history, check whether the last item
        # indicates an incomplete turn that needs restarting.
        # Native terminal transcripts are mirrored from the underlying
        # runtime — a trailing user item can be a real failed native turn —
        # so skip the history load (and its attachment downloads) entirely.
        #
        # Skip the recovery-turn check when the server set
        # suppress_recovery_turn=True in the init envelope.  That flag means
        # the server is about to forward the triggering message immediately
        # after this handshake completes.  If the message was already
        # persisted to DB before the init call (invariant I1), the history
        # load would see it and start a redundant recovery turn; the
        # subsequent forward would then find _active_turns occupied, buffer
        # the message, and re-process it once the recovery turn finishes —
        # causing the first message to be silently ignored (sandbox/lakebox
        # wake) or processed twice (managed relaunch).
        _suppress_recovery = (
            init_context.envelope is not None and init_context.envelope.suppress_recovery_turn
        )
        recovery_id = (
            init_context.envelope.recovery_id
            if init_context.envelope is not None
            and init_context.envelope.resume_interrupted_turn
            and not _suppress_recovery
            else None
        )
        history: list[_JsonObject]
        if is_native_harness(harness_name):
            await _seed_last_server_item_id(session_id)
            history = []
        else:
            history = await _load_history_as_input(session_id)
        # A runner-connect init carries no suppress flag, yet the server may
        # forward the first message concurrently. A forward already past its
        # active-turn check starts the turn itself; a recovery turn started now
        # would be a second turn-start, which the harness answers with a 204
        # injection that surfaces as "turn failed (status 204)".
        forward_in_flight = _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(
            session_id, 0
        )

        def execution_observed() -> bool:
            return (
                initially_active
                or _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(session_id, 0)
                or _turn_bind_epoch.get(session_id) != initial_turn_epoch
                or resource_registry.session_activity_epoch(session_id) != initial_native_activity
            )

        execution_seen = execution_observed()
        recovery_turn = "none"
        if history and not execution_seen and session_id not in _active_turns:
            _session_histories[session_id] = history
            last = history[-1]
            last_type = last.get("type")
            last_role = last.get("role")
            # A turn the user stopped ends on its cancellation marker: nothing to resume.
            needs_turn = (
                (
                    last_type == "message"
                    and last_role == "user"
                    and not is_cancellation_marker(last)
                )
                or last_type == "function_call"
                or last_type == "function_call_output"
            )
            if (
                needs_turn
                and recovery_id is None
                and not _suppress_recovery
                and session_id not in _active_turns
            ):
                recovery_turn = "history_resume"
                _begin_turn_slot(session_id)
                _publish_turn_status(session_id, "running")
                msg_body = {
                    "agent_id": agent_id,
                    "model": body.get("model", agent_id),
                    # Recovery has no live server dispatch carrying renderer state.
                    "browser_renderer_available": False,
                }
                _turn_task = asyncio.create_task(
                    _run_turn_bg(msg_body, session_id),
                    name=f"turn-recover-{session_id}",
                )
                _active_turns[session_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)

        recovery_prompt = (
            init_context.envelope.recovery_prompt if init_context.envelope is not None else None
        )
        if recovery_id is not None and recovery_id not in _recovery_turn_ids.get(
            session_id, set()
        ):
            admitted = True
            if (
                init_context.envelope is not None
                and init_context.envelope.require_recovery_admission
            ):
                admission = await server_client.post(
                    f"/v1/sessions/{session_id}/recovery/admit",
                    params={"recovery_id": recovery_id},
                    timeout=10.0,
                )
                admission.raise_for_status()
                admitted = admission.json().get("admitted") is True
                execution_seen = execution_observed()
                forward_in_flight = _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(
                    session_id, 0
                )
            # Active execution, including a newer message, takes precedence over
            # automatic continuation. Initialization alone cannot consume it.
            if (
                admitted
                and not execution_seen
                and (
                    session_id not in _recovery_blocked_sessions
                    or init_context.envelope is None
                    or not init_context.envelope.require_recovery_admission
                )
                and session_id not in _active_turns
                and not resource_registry.session_turn_is_active(session_id)
            ):
                recovery_turn = "recovery_prompt"
                if is_native_harness(harness_name):
                    _session_histories[session_id] = []
                _begin_turn_slot(session_id)
                _publish_turn_status(session_id, "running")
                recovery_body: _JsonObject = {
                    "agent_id": agent_id,
                    "model": body.get("model", agent_id),
                    "browser_renderer_available": False,
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                recovery_prompt
                                or "Your runner was interrupted while this task was active. "
                                "Continue the existing task from its current state. "
                                "Check any interrupted operation's outcome before repeating it."
                            ),
                        }
                    ],
                }
                if recovery_prompt is not None:
                    recovery_body["stable_id"] = recovery_id
                if not is_native_harness(harness_name):
                    recovery_item: _JsonObject = {
                        "type": "message",
                        "role": "user",
                        "content": recovery_body["content"],
                    }
                    if recovery_prompt is not None:
                        recovery_item["is_meta"] = True
                    _session_histories.setdefault(session_id, []).append(recovery_item)
                recovery_task = asyncio.create_task(
                    _run_turn_bg(recovery_body, session_id), name=f"turn-recover-{session_id}"
                )
                _active_turns[session_id] = recovery_task
                recovery_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(recovery_task)
            _recovery_turn_ids.setdefault(session_id, set()).add(recovery_id)

        status = "running" if session_id in _active_turns else "idle"
        # The recovery decision and its inputs, so a turn that restarted after a
        # reconnect can be attributed to the history heuristic, the server's
        # continuation request, or neither.
        _logger.info(
            "Runner session initialization finished",
            extra=debug_event(
                "runner_session_initialized",
                session_id=session_id,
                stage="session_init",
                status_code=201,
                harness=harness_name,
                status=status,
                recovery_turn=recovery_turn,
                recovery_id=recovery_id,
                resume_interrupted_turn=(
                    init_context.envelope is not None
                    and init_context.envelope.resume_interrupted_turn
                ),
                suppress_recovery_turn=_suppress_recovery,
                execution_seen=execution_seen,
                forward_in_flight=forward_in_flight,
                history_len=len(history),
                last_item_type=history[-1].get("type") if history else None,
            ),
        )
        snapshot = init_context.envelope.snapshot if init_context.envelope is not None else None
        await host_restart_notices.initialized(
            session_id,
            harness=harness_name,
            has_prior_turns=bool(
                (snapshot is not None and (snapshot.external_session_id or snapshot.own_cost_usd))
                or any(item.get("role") == "assistant" for item in history)
            ),
        )
        _initialized_runtimes.add(session_id)
        return JSONResponse(
            status_code=201,
            content={
                "id": session_id,
                "agent_id": agent_id,
                "status": status,
                # Explicit, so a server can tell a runner without the turn from an older one.
                "turn_running": _session_turn_running(session_id),
                # Whether this init created the session's runtime in this process; a runner
                # that already had it reports its turn's outcome itself.
                "runtime_restarted": runtime_restarted,
                "recovery_turn": recovery_turn,
                "created_at": int(_session_start_cache[session_id]),
                "title": None,
                "labels": {},
                "runner_id": None,
                "reasoning_effort": None,
                "items": [],
                "permission_level": None,
                "session_init_protocol_version": (
                    init_context.envelope.protocol_version
                    if init_context.envelope is not None
                    else None
                ),
                "terminal_ready": terminal_ready,
                **(
                    {"inference_config_verified": True}
                    if init_context.envelope is not None
                    and init_context.envelope.snapshot.inference_config is not None
                    else {}
                ),
            },
        )

    @app.post("/v1/sessions")
    async def create_session(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "Session initialization body must be a JSON object.",
                },
            )
        session_id = body.get("session_id")
        agent_id = body.get("agent_id")
        if not isinstance(session_id, str) or not isinstance(agent_id, str):
            return await _initialize_session(body)
        raw_sub_agent_name = body.get("sub_agent_name")
        sub_agent_name = raw_sub_agent_name if isinstance(raw_sub_agent_name, str) else None
        try:
            envelope = parse_runner_session_init_envelope(body)
        except ValueError:
            return await _initialize_session(body)
        key = (
            session_id,
            agent_id,
            sub_agent_name,
            envelope.recovery_id if envelope is not None else None,
        )
        task = _session_init_tasks.get(key)
        joined_in_flight_init = task is not None
        if task is None:
            task = asyncio.create_task(
                _initialize_session(body),
                name=f"session-init-{session_id}",
            )
            _session_init_tasks[key] = task

            def _drop_completed_init(done: asyncio.Task[JSONResponse]) -> None:
                if _session_init_tasks.get(key) is done:
                    _session_init_tasks.pop(key, None)

            task.add_done_callback(_drop_completed_init)
        response = await asyncio.shield(task)
        if (
            joined_in_flight_init
            and response.status_code == 201
            and envelope is not None
            and envelope.session_id == session_id
            and envelope.agent_id == agent_id
            and envelope.sub_agent_name == sub_agent_name
        ):
            # The shared init saved only the first request's instructions. Save this
            # request's value as well, so that its newer text or clear is not lost, but
            # only when its envelope names the same session, as init itself requires.
            remember_session_instructions(
                session_id, envelope.session_instructions, envelope.session_update_instructions
            )
            remember_sdk_session_instructions(
                session_id,
                envelope.sdk_session_instructions,
                session_instructions=envelope.session_instructions,
            )
            remember_session_skills(session_id, envelope.session_skills)
        return JSONResponse(
            status_code=response.status_code,
            content=json.loads(bytes(response.body)),
        )

    @app.get("/v1/sessions/{session_id}/stream")
    async def stream_session(
        session_id: str,
        accepts_inferred_status: bool = False,
        accepts_input_only_failures: bool = False,
    ) -> StreamingResponse:
        global _server_accepts_inferred_status, _server_accepts_input_only_failures
        # A reconnecting server reopens every bound session's stream, idle ones included.
        if accepts_inferred_status:
            _server_accepts_inferred_status = True
        if accepts_input_only_failures:
            _server_accepts_input_only_failures = True
            _wake_input_report_delivery()

        async def _event_generator() -> AsyncIterator[bytes]:
            from omnigent.runtime import pending_elicitations

            queue = _session_event_queues.get(session_id)
            if queue is None:
                queue = asyncio.Queue()
                _session_event_queues[session_id] = queue
            heartbeat_frame = b'data: {"type": "session.heartbeat"}\n\n'
            yield heartbeat_frame
            # The server may have restarted while a harness still awaits an answer.
            # Replaying only live prompts restores its index without replaying turns.
            for pending in pending_elicitations.snapshot_for(session_id):
                yield _encode_sse_event(pending)
            while True:
                # Held input-only reports go only to a server that accepts them; one
                # that does not leaves them held (and the watchdog with them).
                while _server_accepts_input_only_failures and (
                    reports := _undelivered_input_reports.get(session_id)
                ):
                    report = reports[0]
                    try:
                        yield ("data: " + json.dumps(report) + "\n\n").encode("utf-8")
                    except (GeneratorExit, asyncio.CancelledError):
                        return
                    if reports and reports[0] is report:
                        reports.pop(0)
                    if not reports:
                        _undelivered_input_reports.pop(session_id, None)
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=_SESSION_STREAM_HEARTBEAT_S
                    )
                except TimeoutError:
                    yield heartbeat_frame
                    continue
                if event is None:
                    break
                if event is _INPUT_REPORTS_READY:
                    continue
                # Drop inferred edges queued before a reconnect until the new server accepts them.
                if event.get("inferred") is True and not _server_accepts_inferred_status:
                    continue
                frame = "data: " + json.dumps(event) + "\n\n"
                try:
                    yield frame.encode("utf-8")
                except (GeneratorExit, asyncio.CancelledError):
                    bounded_put(
                        queue,
                        event,
                        cap=EVENT_QUEUE_CAP,
                        what="event queue",
                        session_id=session_id,
                    )
                    return
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/v1/sessions/{session_id}")
    async def get_session(session_id: str) -> JSONResponse:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": ("Runner GET /v1/sessions/{id} needs a HarnessProcessManager."),
                },
            )
        # A live session's subprocess can be legitimately unregistered — a
        # fence-fired release after init raced a reset, or an agent-switch
        # teardown awaiting its next-turn respawn — so a missing entry alone
        # is not "no such session": the start cache tracks every session this
        # runner initialized until it is deleted.
        if not process_manager.has_session(session_id) and session_id not in _session_start_cache:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "not_found",
                    "detail": (f"No session '{session_id}' on this runner."),
                },
            )
        has_turn = _session_turn_running(session_id) or process_manager.has_active_turn(session_id)
        status = "running" if has_turn else "idle"
        # A failed setup has no active turn; retain its failure in server status probes.
        if not has_turn and _native_pane_status.get(session_id) == "failed":
            status = "failed"
        agent_id = _session_agent_ids.get(session_id)
        if agent_id is None:
            # An agent-cache reset retires the binding while the session
            # stays live, so a registered session can transiently lack it.
            # The server snapshot is the authoritative binding; serve it
            # rather than failing the read (the next turn re-memoizes).
            snapshot = await _session_snapshot(session_id)
            if snapshot.ok and snapshot.agent_id is not None:
                _logger.info(
                    "session agent binding absent from cache; serving the server snapshot binding",
                    extra={"session_id": session_id},
                )
                agent_id = snapshot.agent_id
        if agent_id is None:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_error",
                    "detail": (
                        f"Session '{session_id}' registered but agent_id missing from cache."
                    ),
                },
            )
        created_at = _session_start_cache.get(session_id)
        if created_at is None:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_error",
                    "detail": (
                        f"Session '{session_id}' registered but start_time missing from cache."
                    ),
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "id": session_id,
                "agent_id": agent_id,
                "status": status,
                "created_at": int(created_at),
                "title": None,
                "labels": {},
                "runner_id": None,
                "reasoning_effort": None,
                "items": [],
                "permission_level": None,
            },
        )

    @app.delete("/v1/sessions/{session_id}")
    async def delete_session(session_id: str) -> JSONResponse:
        from omnigent.runtime import pending_elicitations

        await _cancel_session_compaction(session_id)
        resource_registry.note_terminal_control_request(session_id, "delete_session")
        _cancel_claude_prompt_waiter(session_id)
        _session_message_buffers.pop(session_id, None)
        _undelivered_input_reports.pop(session_id, None)
        # Stop initialization before it can recreate resources during teardown.
        init_tasks = [
            task
            for key, task in list(_session_init_tasks.items())
            if key[0] == session_id and not task.done()
        ]
        for init_task in init_tasks:
            init_task.cancel()
        if init_tasks:
            # Bound cleanup time; log init failures so resource teardown still runs.
            _finished, pending = await asyncio.wait(
                set(init_tasks), timeout=_SESSION_INIT_CANCEL_TIMEOUT_S
            )
            if pending:
                _logger.warning(
                    "Cancelled session init for %s did not finish within %.0fs",
                    session_id,
                    _SESSION_INIT_CANCEL_TIMEOUT_S,
                )
            for done_task in _finished:
                if not done_task.cancelled() and done_task.exception() is not None:
                    _logger.warning(
                        "Session init for %s failed while being cancelled: %r",
                        session_id,
                        done_task.exception(),
                    )
        await _cancel_subagent_recovery(session_id)
        turn_task = _active_turns.pop(session_id, None)
        if turn_task is not None and isinstance(turn_task, asyncio.Task):
            _log_turn_cancellation_request(session_id, "session_delete")
            turn_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn_task
        await mcp_execution_registry.cancel_session(session_id)
        # A tool finishing during teardown may have queued another request.
        await _cancel_session_compaction(session_id)
        _compaction_stopped_turns.discard(session_id)
        await cancel_session_questions(session_id)
        _session_message_buffers.pop(session_id, None)
        _live_response_id.pop(session_id, None)
        _live_mcp_turns.pop(session_id, None)
        _turn_occurrences.pop(session_id, None)
        # Clear all desync/turn state so a recreated same-id session starts clean.
        _turn_bind_epoch.pop(session_id, None)
        _turn_handoff_state.pop(session_id, None)
        _recovery_turn_ids.pop(session_id, None)
        _recovery_blocked_sessions.discard(session_id)
        _desync_terminalized.pop(session_id, None)
        _desynced_sessions.discard(session_id)
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _forget_native_pane_status(session_id)
        _native_interrupt_runner.clear_pending_interrupt(session_id)
        _ingest_next_seq.pop(session_id, None)
        _ingest_now_serving.pop(session_id, None)
        _turn_pending_ids.pop(session_id, None)
        ingest_cond = _ingest_cond.pop(session_id, None)
        if ingest_cond is not None:
            # Wake waiters on the dropped gate, so a cancelled ticket's
            # retirement sees it gone and ends instead of waiting forever.
            async with ingest_cond:
                ingest_cond.notify_all()
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        _interrupted_sessions.discard(session_id)
        await _native_runtime.teardown_codex_native_app_server(session_id)
        await _cancel_auto_forwarder_task(session_id)
        # The qwen forwarder is gone, so its pending Stops can never be matched.
        from omnigent.harnesses.qwen_native.bridge import (
            bridge_dir_for_session_id as qwen_bridge_dir_for_session_id,
        )
        from omnigent.harnesses.qwen_native.bridge import clear_turn_interrupted

        clear_turn_interrupted(qwen_bridge_dir_for_session_id(session_id))
        # Close any OpenCode server that no forwarder adopted.
        await _native_runtime.teardown_opencode_native_server(session_id)

        if process_manager is not None:
            await process_manager.forward_cancel(session_id)

        queue = _session_event_queues.get(session_id)
        if queue is not None:
            queue.put_nowait(None)

        if process_manager is not None:
            await process_manager.release(session_id)

        await resource_registry.cleanup_session(session_id)

        _disarm_native_completion(session_id)
        await _delete_native_bridge_dirs(
            server_client=server_client,
            session_id=session_id,
        )

        # The SDK harnesses' router is started here (not by a terminal launch
        # path), so this is its only teardown: without it the session leaks an
        # HTTP server, its thread, and a live bearer token on disk.
        from omnigent.runner.subagent_routing import shutdown_session_router

        await asyncio.to_thread(shutdown_session_router, session_id)
        forget_session_routing_class(session_id)

        from omnigent.runner.tool_dispatch import forget_spawn_family

        forget_spawn_family(session_id)
        forget_session_instructions(session_id)
        await host_restart_notices.forget(session_id)

        # Increment before clearing caches so in-flight fills see a changed
        # generation and discard rather than repopulating entries for a dead
        # (or reborn) session.
        _session_cache_generations[session_id] = _session_cache_generations.get(session_id, 0) + 1

        _session_spec_cache.pop(session_id, None)
        _session_spec_start_harness.pop(session_id, None)
        _session_spec_sub_agent.pop(session_id, None)
        _session_root_spec_cache.pop(session_id, None)
        _session_sub_agent_refusals.pop(session_id, None)
        if spec_workdir_cleanup is not None:
            await spec_workdir_cleanup(session_id)
        _session_harness_overrides.pop(session_id, None)
        _session_skills_cache.pop(session_id, None)
        _session_cursor_model_names.pop(session_id, None)
        _drop_session_claude_launch_config(session_id)
        _initialized_runtimes.discard(session_id)
        _session_start_cache.pop(session_id, None)
        _session_workspace_cache.pop(session_id, None)
        _session_genie_modes.pop(session_id, None)
        _session_snapshot_cache.pop(session_id, None)
        _turn_automation_delegation.pop(session_id, None)
        _session_snapshot_locks.pop(session_id, None)
        _session_init_envelopes.pop(session_id, None)
        _session_reasoning_effort.pop(session_id, None)
        _session_spec_locks.pop(session_id, None)
        _session_fs_registries.pop(session_id, None)
        _session_agent_ids.pop(session_id, None)
        _session_tool_schemas.pop(session_id, None)
        _session_tool_schemas_routing.pop(session_id, None)
        _instruction_delivery_warned.pop(session_id, None)
        _session_sub_agent_resolved.pop(session_id, None)
        if _binding := _session_comment_relays.pop(session_id, None):
            _binding.relay.close()
        _session_histories.pop(session_id, None)
        _last_server_item_id.pop(session_id, None)
        for pending in pending_elicitations.snapshot_for(session_id):
            pending_elicitations.resolve(session_id, pending["elicitation_id"])
        if torn_down_event_queue := _session_event_queues.pop(session_id, None):
            # A suspended event stream may still re-put its event on cancellation.
            retire_bounded_queue(torn_down_event_queue)
        if torn_down_inbox := _session_inboxes.pop(session_id, None):
            # Late async-tool cancellations still hold this queue and report into it.
            retire_bounded_queue(torn_down_inbox)
        forget_bounded_queue_drops(session_id)
        _subagent_recovery_done.discard(session_id)
        _subagent_recovery_locks.pop(session_id, None)
        _subagent_wake_pending.discard(session_id)
        _latest_child_questions.pop(session_id, None)
        _stranded_wake_parents.discard(session_id)
        _wake_not_run_actors.pop(session_id, None)
        _stranded_wake_kinds.pop(session_id, None)
        _last_rewake_notice.pop(session_id, None)
        _latest_async_results.pop(session_id, None)
        _async_results_by_handle.pop(session_id, None)
        _deferred_async_result_wakes.discard(session_id)
        _session_sub_agent_names.pop(session_id, None)
        unregister_child_session(session_id)
        unregister_subagent_work_for_session(session_id)
        if filesystem_registry is not None:
            filesystem_registry.unregister_conversation(session_id)
        for _task, evt in _session_async_tasks.pop(session_id, {}).values():
            evt.set()
        for _tmr in _session_timers.pop(session_id, {}).values():
            _tmr.cancel()
        _version_cache.pop(session_id, None)
        stale_resp_ids = [rid for rid, cid in _resp_to_conv.items() if cid == session_id]
        for rid in stale_resp_ids:
            _resp_to_conv.pop(rid, None)

        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.deleted",
                "deleted": True,
            },
        )

    async def _post_unconfirmed_steer_notice(conv_id: str) -> None:
        """Append the notice for a steer the harness may not have taken to the transcript."""
        # The server deduplicates external items by source_id across attempts.
        source_id = f"unconfirmed-steer:{uuid.uuid4().hex}"

        async def send(timeout: float) -> None:
            resp = await server_client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "external_conversation_item",
                    "data": {
                        "source_id": source_id,
                        "item_type": "error",
                        "item_data": dict(_UNCONFIRMED_STEER_NOTICE),
                    },
                },
                timeout=timeout,
            )
            resp.raise_for_status()

        def retryable(error: httpx.HTTPError) -> bool:
            return clearly_unaccepted(error) or (
                isinstance(error, httpx.HTTPStatusError)
                and error.response.status_code in (429, 502, 503, 504)
            )

        try:
            await retry_unaccepted(send, budget=10.0, retryable=retryable)
        except (httpx.HTTPError, RuntimeError, TimeoutError):
            _logger.warning(
                "Failed to post the unconfirmed-steer notice for %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )

    def _start_unconfirmed_steer_notice(conv_id: str) -> None:
        """Post the unconfirmed-steer notice without holding up the turn's stream."""
        notice = asyncio.get_running_loop().create_task(
            _post_unconfirmed_steer_notice(conv_id), name=f"unconfirmed-steer-notice-{conv_id}"
        )
        _background_tasks.add(notice)
        notice.add_done_callback(_background_tasks.discard)

    async def _persist_cancellation_items(
        conv_id: str,
        items: list[_JsonObject],
    ) -> None:
        import uuid as _uuid

        response_id = f"cancel_{_uuid.uuid4().hex}"
        for item in items:
            item_type = item.get("type", "message")
            item_data = {k: v for k, v in item.items() if k != "type"}
            try:
                await server_client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": item_type,
                            "item_data": item_data,
                            "response_id": response_id,
                        },
                    },
                    timeout=10.0,
                )
            except (httpx.HTTPError, RuntimeError):
                _logger.warning(
                    "Failed to persist cancellation item for %s: %s",
                    conv_id,
                    item_type,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )

    def _note_session_harness_override(conv_id: str, harness_override: str | None) -> bool:
        """Record the harness a session was forwarded, so reads match the run.

        A routed child arrives with ``harness_override`` naming a harness its
        (sub-)agent spec never declared — Smart Routing picks it on the first
        message. The ``"auto"`` sentinel is not a harness, so it is ignored.

        :param conv_id: Session/conversation id, e.g. ``"conv_child456"``.
        :param harness_override: The forwarded override, e.g. ``"codex"``.
        :returns: Whether changing the target retired the effective spec cache.
        """
        if not harness_override or harness_override == "auto":
            return False
        if _session_harness_overrides.get(conv_id) == harness_override:
            return False
        _session_spec_cache.pop(conv_id, None)
        _session_spec_start_harness.pop(conv_id, None)
        _session_spec_sub_agent.pop(conv_id, None)
        _session_cache_generations[conv_id] = _session_cache_generation(conv_id) + 1
        _session_harness_overrides[conv_id] = harness_override
        return True

    def _session_harness_name(conv_id: str, *, spec: AgentSpec | None = None) -> str | None:
        # The override wins: a routed session runs the harness the server
        # pinned, not the one its spec declares. Reading the spec here left a
        # sub-agent whose spec says ``claude-native`` looking native while it
        # actually ran ``claude-sdk``, so its completion was never pushed to
        # the parent inbox (the native path that owes it never ran).
        snapshot = _session_snapshot_cache.get(conv_id)
        override = _session_harness_overrides.get(conv_id) or (
            snapshot.harness if snapshot is not None else None
        )
        if override and override != "auto":
            return canonicalize_harness(override) or override
        entry = spec if spec is not None else _session_spec_cache.get(conv_id)
        if entry is None:
            return None
        h = entry.executor.config.get("harness") or entry.executor.type
        return canonicalize_harness(h) or h

    def _native_turn_outcome_is_forwarder_confirmed(conv_id: str) -> bool:
        """Whether this session's forwarder distinguishes finished from aborted turns."""
        agent = native_coding_agent_for_harness(_session_harness_name(conv_id))
        return agent is not None and agent.key in _TURN_OUTCOME_CONFIRMING_NATIVE_AGENTS

    def _publish_turn_status(
        conv_id: str,
        status: str,
        error: Mapping[str, object] | None = None,
        *,
        source_error: Mapping[str, object] | None = None,
        response_id: str | None = None,
    ) -> None:
        if status == "running":
            # A new turn pulls any backed-off native idle watcher back to the
            # base cadence so session status tracks the turn, not a slow poll.
            resource_registry.wake_session_terminal_watchers(conv_id)
        if status == "waiting" and not (
            _server_version is not None and _version_supports_waiting_status(_server_version)
        ):
            status = "running"
        harness = _session_harness_name(conv_id)
        if status != "failed" and harness in {
            "claude-native",
            "pi-native",
            "cursor-native",
            "kiro-native",
            "goose-native",
            "qwen-native",
            "kimi-native",
            "hermes-native",
        }:
            return
        if status == "idle" and harness == "codex-native":
            return
        # agy's reader closes a turn it saw start, but never sees one agy did not run (/clear).
        if (
            status == "idle"
            and harness == "antigravity-native"
            and conv_id in _forwarder_turn_open
        ):
            return
        event: _JsonObject = {"type": "session.status", "status": status}
        if error is not None:
            event["error"] = error
        if response_id is not None:
            # Name the turn this edge closes. The web UI already rendered the
            # response's own terminal error; the id lets it recognise this edge
            # as the same failure instead of adding a second card.
            event["response_id"] = response_id
        if status == "failed":
            source = source_error if source_error is not None else (error or {})
            dimensions: dict[str, str] = {}
            for key in ("code", "type", "status"):
                value = source.get(key)
                if (isinstance(value, int) and not isinstance(value, bool)) or (
                    isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,128}", value)
                ):
                    dimensions[f"source_{key}"] = str(value)
            # Canonical broken-turn signal: every failed turn shown in the UI
            # funnels through here, so log once at ERROR for the dashboard.
            _logger.error(
                "turn surfaced to UI as failed for %s (harness=%s): %s",
                conv_id,
                harness,
                error,
                extra=debug_event(
                    "runner_turn_failed",
                    session_id=conv_id,
                    harness=harness,
                    response_id=response_id,
                    **failure_log_attributes(source.get("failure_context")),
                    **dimensions,
                ),
            )
        _publish_event(conv_id, event)

    def _is_native_harness(conv_id: str) -> bool:
        return is_native_harness(_session_harness_name(conv_id))

    async def _codex_native_bridge_state_and_dir_for_session(
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> tuple[CodexNativeBridgeState | None, Path]:
        # Resolve the directory and read its state from one label lookup, so a
        # caller clearing or idling the bridge acts on the same one the state
        # came from; a second lookup can fall back to conv id and pick another.
        from omnigent.harnesses.codex_native.bridge import read_bridge_state

        bridge_dir = await _codex_native_bridge_dir_for_session(conv_id)
        state = read_bridge_state(bridge_dir)
        if state is None:
            _logger.log(
                missing_state_log_level,
                "Codex-native %s skipped for %s: no bridge state.",
                action,
                conv_id,
            )
            return None, bridge_dir
        if state.session_id != conv_id:
            _logger.warning(
                "Codex-native %s skipped for %s: bridge belongs to %s.",
                action,
                conv_id,
                state.session_id,
            )
            return None, bridge_dir
        return state, bridge_dir

    async def _codex_native_bridge_state_for_session(
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> CodexNativeBridgeState | None:
        state, _ = await _codex_native_bridge_state_and_dir_for_session(
            conv_id, action=action, missing_state_log_level=missing_state_log_level
        )
        return state

    async def _codex_native_bridge_dir_for_session(conv_id: str) -> Path:
        """
        Bridge directory for a codex-native session.

        Prefer the bridge id label, then the runner's latest launch directory,
        so a failed label callback still reaches the directory the forwarder polls.

        :param conv_id: Conversation id, e.g. ``"conv_abc123"``.
        :returns: The session's bridge directory.
        """
        from omnigent.harnesses.codex_native.bridge import (
            CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
        )

        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_id = labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
        return (
            bridge_dir_for_bridge_id(bridge_id)
            if bridge_id
            else _native_runtime.codex_native_bridge_dir(conv_id)
        )

    def _codex_goal_bridge_is_inactive(conv_id: str, state: CodexNativeBridgeState) -> bool:
        """Recognize an unloaded bridge without a recorded startup failure."""
        from omnigent.harnesses.codex_native.bridge import (
            bridge_dir_for_codex_home,
            read_bridge_startup_error,
            read_bridge_state,
        )

        registry = resource_registry.terminal_registry
        if (
            registry is None
            or registry.get(conv_id, "codex", "main") is not None
            or conv_id in _native_runtime._AUTO_CODEX_APP_SERVERS
        ):
            return False
        bridge_dir = bridge_dir_for_codex_home(Path(state.codex_home))
        return (
            read_bridge_state(bridge_dir) == state
            and read_bridge_startup_error(bridge_dir) is None
        )

    codex_goal_runner = CodexGoalRunner(
        bridge_state_and_dir_for_session=_codex_native_bridge_state_and_dir_for_session,
        client_safe_error_detail=_client_safe_error_detail,
        logger=_logger,
        bridge_is_inactive=_codex_goal_bridge_is_inactive,
    )

    async def _native_cost_popup_config_file(conv_id: str, harness: str) -> Path:
        from omnigent.cli_auth import databricks_request_headers
        from omnigent.harnesses.opencode_native.bridge import write_cost_popup_config
        from omnigent.runner._entry import _make_auth_token_factory

        if harness == "claude-native":
            from omnigent.harnesses.claude_native import bridge as _cnb

            bridge_id = await _claude_native_bridge_id_for_session(
                server_client=server_client, session_id=conv_id
            )
            bridge_dir = _cnb.bridge_dir_for_bridge_id(bridge_id)
        elif harness == "opencode-native":
            from omnigent.harnesses.opencode_native.bridge import (
                bridge_dir_for_bridge_id as _oc_bridge_dir,
            )

            bridge_dir = _oc_bridge_dir(conv_id)
        else:  # codex-native
            from omnigent.harnesses.codex_native import bridge as _cxb

            bridge_dir = _cxb.bridge_dir_for_bridge_id(conv_id)

        _server_url = _required_runner_env("RUNNER_SERVER_URL")
        _factory = await asyncio.to_thread(_make_auth_token_factory)
        _token = await asyncio.to_thread(_factory) if _factory is not None else None
        return await asyncio.to_thread(
            write_cost_popup_config,
            bridge_dir,
            ap_server_url=_server_url,
            ap_auth_headers=databricks_request_headers(_server_url, bearer_token=_token),
        )

    async def _repop_pending_cost_popup_on_attach(
        conv_id: str,
        socket_path: str,
        tmux_target: str,
    ) -> None:
        harness = _session_harness_name(conv_id)
        if harness not in ("claude-native", "codex-native", "opencode-native"):
            return
        from omnigent.inner.databricks_executor import DatabricksAuthError
        from omnigent.native.native_cost_popup import launch_cost_popup, wait_for_tmux_client

        attached = await asyncio.to_thread(
            wait_for_tmux_client, socket_path, tmux_target, timeout_s=5.0
        )
        if not attached:
            return
        try:
            resp = await server_client.get(
                f"/v1/sessions/{conv_id}", params=_SESSION_METADATA_PARAMS, timeout=10.0
            )
        except httpx.HTTPError:
            return
        except DatabricksAuthError as exc:
            # Best-effort: the host credential service may be unable to sign the request.
            _logger.warning("Skipping cost popup repopulation for %s: %s", conv_id, exc)
            return
        if resp.status_code != 200:
            return
        pending = resp.json().get("pending_elicitations") or []
        approval = next(
            (
                e
                for e in pending
                if isinstance(e, dict)
                and isinstance(e.get("params"), dict)
                and e["params"].get("phase") in ("request", "tool_call", "llm_request")
            ),
            None,
        )
        if approval is None:
            return
        elicitation_id = approval.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            return
        message = approval["params"].get("message") or "Approval required"
        policy_name = approval["params"].get("policy_name")
        config_file = await _native_cost_popup_config_file(conv_id, harness)
        await asyncio.to_thread(
            launch_cost_popup,
            socket_path,
            tmux_target,
            config_file,
            session_id=conv_id,
            elicitation_id=elicitation_id,
            message=message,
            policy_name=policy_name if isinstance(policy_name, str) and policy_name else None,
        )

    _session_history = build_session_history(
        _background_tasks=_background_tasks,
        _last_server_item_id=_last_server_item_id,
        _persist_cancellation_items=_persist_cancellation_items,
        _session_histories=_session_histories,
        _session_spec_cache=_session_spec_cache,
        server_client=server_client,
    )
    _append_cancellation_items = _session_history.append_cancellation_items
    _convert_raw_items_to_input = _session_history.convert_raw_items_to_input
    _extract_last_assistant_text = _session_history.extract_last_assistant_text
    _handle_harness_compaction = _session_history.handle_harness_compaction
    _load_history_as_input = _session_history.load_history_as_input
    _seed_last_server_item_id = _session_history.seed_last_server_item_id

    _sign_in_watch = build_sign_in_watch(
        _background_tasks=_background_tasks,
        _session_harness_name=_session_harness_name,
        # Late-bound: the queue helpers that own the hold are defined further down.
        _claim_sign_in_release=lambda conv_id: _claim_sign_in_release(conv_id),
        _release_sign_in_hold=lambda conv_id: _release_sign_in_hold(conv_id),
        _sign_in_watchers=_sign_in_watchers,
        resource_registry=resource_registry,
        server_client=server_client,
    )
    _native_pane_names = _sign_in_watch.native_pane_names
    _start_sign_in_watch = _sign_in_watch.start_sign_in_watch
    _post_sign_in_hold_notice = _sign_in_watch.post_sign_in_hold_notice

    def _remember_taken_input(
        conv_id: str, body: Mapping[str, Any], *, active: bool = False
    ) -> None:
        accepted = _taken_input(body)
        for identity in _taken_input_identities(body):
            taken = _turn_pending_ids.setdefault(conv_id, _TakenInputIds())
            taken.remember(identity, accepted)
            if active:
                taken[identity] = accepted

    def _forget_refused_input(conv_id: str, body: Mapping[str, Any]) -> None:
        taken = _turn_pending_ids.get(conv_id)
        if taken is not None:
            for identity in _taken_input_identities(body):
                taken.stored.pop(identity, None)

    def _release_taken_turn(conv_id: str) -> None:
        taken = _turn_pending_ids.get(conv_id)
        if taken is not None:
            taken.clear()
            taken.expire()
            if not taken.stored:
                _turn_pending_ids.pop(conv_id, None)

    def _begin_turn_slot(
        conv_id: str,
        body: Mapping[str, Any] | None = None,
        *,
        inputs: list[dict[str, Any]] | None = None,
    ) -> None:
        """Bind the ``None`` sentinel and stamp a fresh epoch for the new turn.

        Must be used instead of a bare ``_active_turns[conv] = None`` so recovery can detect
        a replacement turn that ran and finished during a teardown await.

        :param conv_id: Session whose turn slot is bound.
        :param body: Forwarded message that starts the turn, when there is one.
        :param inputs: Original inputs when the existing queue drain coalesces a batch.
        """
        _active_turns[conv_id] = None
        _compaction_stopped_turns.discard(conv_id)
        turn_inputs = inputs if inputs is not None else [body] if body is not None else []
        _turn_occurrences[conv_id] = _shared_scheduled_run(turn_inputs)
        _turn_bind_epoch[conv_id] = next(_turn_epoch_seq)
        note_message_turn_started(conv_id, _turn_bind_epoch[conv_id])
        _turn_handoff_state[conv_id] = (_turn_bind_epoch[conv_id], False)
        taken = _turn_pending_ids.setdefault(conv_id, _TakenInputIds())
        taken.clear()
        for turn_input in turn_inputs:
            pending_id = turn_input.get("pending_id")
            if isinstance(pending_id, str):
                taken[pending_id] = _taken_input(turn_input)
            _remember_taken_input(conv_id, turn_input, active=True)

    def _message_already_taken(conv_id: str, body: Mapping[str, Any]) -> _TakenInput | None:
        """Reject a repeated accepted input, without confusing persistence with acceptance."""
        pending_id = body.get("pending_id")
        identities = _taken_input_identities(body)
        persisted_id = body.get("persisted_item_id")
        if isinstance(persisted_id, str) and persisted_id:
            # An edited send can reuse a client alias but has a distinct stored item.
            identities = {f"stored:{persisted_id}"}
            pending_id = None
        taken = _turn_pending_ids.get(conv_id)
        if taken is not None:
            for identity in identities:
                accepted = taken.accepted(identity)
                if accepted is None and conv_id in _active_turns:
                    accepted = taken.get(identity)
                if accepted is not None:
                    return accepted
            if conv_id in _active_turns and isinstance(pending_id, str) and pending_id in taken:
                return taken[pending_id]
        for queued in _session_message_buffers.get(conv_id, ()):
            if (isinstance(pending_id, str) and queued.get("pending_id") == pending_id) or (
                identities & _taken_input_identities(queued)
            ):
                return _taken_input(queued)
        return None

    def _release_live_turn_markers(conv_id: str) -> None:
        """Clear ``_live_response_id`` and the process-manager in-flight marker atomically.

        The two stores represent one fact; clearing only one leaves the idle reaper stuck.
        """
        _live_response_id.pop(conv_id, None)
        _live_mcp_turns.pop(conv_id, None)
        _turn_occurrences.pop(conv_id, None)
        if (handoff := _turn_handoff_state.get(conv_id)) is not None and handoff[
            0
        ] == _turn_bind_epoch.get(conv_id):
            _turn_handoff_state.pop(conv_id, None)
        if process_manager is not None:
            process_manager.clear_in_flight(conv_id)

    def _sweep_dead_turn_slot(conv_id: str, occupant: asyncio.Task[None] | None) -> bool:
        """Remove a completed turn and all its per-turn tokens together (identity-guarded).

        Returns ``True`` if swept, ``False`` if a newer turn already owns the slot.
        """
        if _active_turns.get(conv_id) is not occupant:
            return False
        _active_turns.pop(conv_id, None)
        _release_taken_turn(conv_id)
        _release_live_turn_markers(conv_id)
        _interrupted_sessions.discard(conv_id)
        return True

    def _has_live_turn(conv_id: str) -> bool:
        """Whether a turn slot holds unfinished work; a done Task is a leftover, not a turn."""
        if conv_id not in _active_turns:
            return False
        target = _active_turns[conv_id]
        return not (isinstance(target, asyncio.Task) and target.done())

    def _settle_stop_without_turn(conv_id: str) -> None:
        """Publish ``idle`` after a stop that found no turn, so a stale server ``running`` clears.

        Skipped while work remains (a turn, an in-flight response or a buffered message), after a
        failed setup, and for sessions this runner never initialized.
        """
        if conv_id in _active_turns or _session_message_buffers.get(conv_id):
            return
        if process_manager is not None and process_manager.has_active_turn(conv_id):
            return
        if _native_pane_status.get(conv_id) == "failed":
            return
        known = conv_id in _session_start_cache or (
            process_manager is not None and process_manager.has_session(conv_id)
        )
        if known:
            _publish_turn_status(conv_id, "idle")

    def _settle_confirmed_antigravity_stop(
        conv_id: str, response: Response, *, had_live_turn: bool, epoch: int
    ) -> None:
        """Reconcile an agy-confirmed idle Stop that found no runner turn.

        A cancelled terminal turn (204) gets its interruption marker; a turn that
        had already finished (200) gets none. Either way a stale ``running`` clears,
        unless a newer turn or buffered message now owns the session.
        """
        if (
            response.status_code not in (200, 204)
            or had_live_turn
            or _has_live_turn(conv_id)
            or _turn_bind_epoch.get(conv_id, 0) != epoch
        ):
            return
        if response.status_code == 204:
            _append_cancellation_items(conv_id)
        _settle_stop_without_turn(conv_id)

    async def _settle_codex_native_stop(conv_id: str) -> None:
        """
        Publish ``idle`` once a Stop has ended a Codex-native turn that Codex itself never ran.

        Codex's own turn events close a Codex session's ``running`` edge, so a turn
        stopped before its message reached Codex (held while Codex was starting) has
        nothing else to close it. A turn Codex accepted keeps its own lifecycle.

        :param conv_id: Session whose turn the Stop ended.
        """
        if _session_harness_name(conv_id) != "codex-native":
            return
        state = await _codex_native_bridge_state_for_session(
            conv_id, action="stop", missing_state_log_level=logging.DEBUG
        )
        if state is not None and state.active_turn_id is not None:
            return
        # Checked after the await, with no await before the publish: a turn that
        # started meanwhile keeps its own status.
        if conv_id in _active_turns or _session_message_buffers.get(conv_id):
            return
        _publish_event(conv_id, {"type": "session.status", "status": "idle"})
        resource_registry.note_external_session_status(conv_id, "idle")

    def _on_proxy_stream_end(
        conv_id: str,
        *,
        error: dict[str, Any] | None = None,
        owner_response_id: str | None = None,
        sign_in_hold: bool = False,
        cancelled: bool = False,
        native_acceptance: NativeTurnAcceptance | None = None,
        acceptance_request: _subagent_work._ChildAcceptanceRequest | None = None,
    ) -> None:
        # Harness children record PRs without a server client; report them as the turn ends.
        pr_reports.notify(conv_id)
        # Stale-finalizer guard: when owner_response_id no longer matches the live response,
        # a newer turn has taken over — skip all conversation-state mutations.
        if owner_response_id is not None and _live_response_id.get(conv_id) != owner_response_id:
            _logger.debug(
                "proxy stream end for %s ignored: response %s superseded by %s",
                conv_id,
                owner_response_id,
                _live_response_id.get(conv_id),
                extra={"session_id": conv_id},
            )
            return

        _active_turns.pop(conv_id, None)
        _release_taken_turn(conv_id)
        _release_live_turn_markers(conv_id)
        # A claude-sdk `/compact` turn that ended without emitting
        # `response.compaction.completed` produced no compaction (nothing to
        # compact, or the turn failed before/without streaming). Clear the
        # up-front spinner with `failed` here — the single turn-end convergence
        # point, reached on every exit path (clean end, setup error, cancel) — so
        # no path strands the spinner or leaks the flag into a later turn's
        # compaction signalling. A successful compaction already discarded the
        # flag on `response.compaction.completed`, making this a no-op then.
        if conv_id in _sdk_compact_inprogress:
            _sdk_compact_inprogress.discard(conv_id)
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
        # Transport-loss ending desyncs harness from runner; flag for clean rebind.
        if error is not None and error.get("code") == "connection_error":
            _desynced_sessions.add(conv_id)
        has_buffered = bool(_session_message_buffers.get(conv_id))
        inbox_recovery_checked = False
        was_interrupted = conv_id in _interrupted_sessions
        # Suppress terminal only if desync recovery claimed the token for THIS generation's epoch.
        _suppress_status = _desync_terminalized.get(conv_id) == _turn_bind_epoch.get(conv_id, 0)
        if _suppress_status:
            _desync_terminalized.pop(conv_id, None)
        if was_interrupted or cancelled:
            _interrupted_sessions.discard(conv_id)
            if was_interrupted:
                _append_cancellation_items(conv_id)
            if not has_buffered and not _suppress_status:
                _publish_turn_status(conv_id, "idle")
        elif sign_in_hold:
            # Nothing failed: the queued message is sent once the sign-in completes.
            pass
        elif error is not None:
            if not has_buffered or error.get("code") != "databricks_sign_in_pending":
                # Only a refusal that ended the wait fails the queue behind it too; after
                # any other end, a later refusal waits afresh.
                _sign_in_holds.pop(conv_id, None)
            elif (hold := _sign_in_holds.get(conv_id)) is not None:
                # The resend failed, so no resend is in flight any more.
                hold.resent = False
            normalized_error = _normalize_turn_error(error)
            if not _suppress_status:
                _publish_turn_status(
                    conv_id,
                    "failed",
                    error=normalized_error,
                    source_error=error,
                    response_id=owner_response_id,
                )
            if normalized_error.get("code") == "databricks_sign_in_pending":
                _start_sign_in_watch(conv_id)
        else:
            # A delivered turn proves the pane takes input, so any sign-in wait is over,
            # and a watcher still polling could only ask for a resend that already happened.
            _sign_in_holds.pop(conv_id, None)
            if (watcher := _sign_in_watchers.pop(conv_id, None)) is not None:
                watcher.cancel()
            if not has_buffered and not _suppress_status:
                # Schedule unread inbox results before deciding the session is done.
                # An intermediate idle lets headless clients stop the runner early.
                _rewake_parent_if_inbox_stranded(conv_id)
                inbox_recovery_checked = True
                children = _subagent_work_by_parent.get(conv_id, set())
                has_running_children = any(
                    (entry := _subagent_work_by_child.get(child_id)) is not None
                    and entry.status in ("launching", "running", "waiting")
                    for child_id in children
                )
                waiting = has_running_children or conv_id in _subagent_wake_pending
                _publish_turn_status(conv_id, "waiting" if waiting else "idle")
        if was_interrupted or cancelled:
            if conv_id in _desynced_sessions and not has_buffered:
                # This turn was torn down by desync recovery (which sets the
                # interrupt marker to unwind the harness), NOT by a user
                # interrupt — and it publishes a terminal desync ``failed``. Report
                # the sub-agent FAILED so the parent wake/result matches that
                # ``failed``, rather than a contradictory ``cancelled``.
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="failed",
                    output="Error: sub-agent turn failed: runner turn-context desync.",
                    turn=_turn_bind_epoch.get(conv_id),
                )
            else:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="cancelled",
                    output=None,
                    turn=_turn_bind_epoch.get(conv_id),
                )
        elif error is not None:
            _mark_subagent_terminal_and_wake(
                conv_id,
                status="failed",
                output=f"Error: sub-agent turn failed: {error.get('message', 'unknown')}",
                turn=_turn_bind_epoch.get(conv_id),
            )
        elif not _is_native_harness(conv_id) and not has_buffered:
            _mark_subagent_terminal_and_wake(
                conv_id,
                status="completed",
                output=_extract_last_assistant_text(conv_id),
                turn=_turn_bind_epoch.get(conv_id),
            )
        elif _is_native_harness(conv_id):
            # A clean native turn end acknowledges prompt submission, so the
            # dispatch leaves ``launching`` even when no running edge is relayed.
            mark_subagent_work_started(conv_id)
            if _session_harness_name(conv_id) == _CODEX_NATIVE_HARNESS:
                # Codex reports every turn start it begins; bound a child that never does.
                arm_subagent_child_start_timeout(
                    conv_id, acceptance=native_acceptance, request=acceptance_request
                )
        if inbox_recovery_checked:
            return
        try:
            loop = asyncio.get_running_loop()
            _cont = loop.create_task(
                _check_and_start_next_turn(conv_id),
            )
            _cont.add_done_callback(_background_tasks.discard)
            _background_tasks.add(_cont)
        except RuntimeError:
            pass

    async def _cancel_active_turn(
        conv_id: str, expected_task: asyncio.Task[None] | None = None
    ) -> bool:
        turn_task = _active_turns.get(conv_id)
        if not isinstance(turn_task, asyncio.Task):
            return False
        if turn_task.done():
            # A completed generation left in the slot is a CORPSE (same class as
            # _cancel_inprocess_turn's done-task handling). This IS reachable: a
            # live task cancel-forwarded by _cancel_inprocess_turn can COMPLETE
            # during the intervening _forward_harness_interrupt await, arriving
            # here done — and it carries an _interrupted_sessions token that must
            # be cleared or it taints the next turn. Sweep it (tokens included),
            # honoring expected_task.
            if expected_task is None or turn_task is expected_task:
                _sweep_dead_turn_slot(conv_id, turn_task)
            return False
        if expected_task is not None and turn_task is not expected_task:
            return False
        turn_epoch = _turn_bind_epoch.get(conv_id, 0)
        _log_turn_cancellation_request(
            conv_id,
            "desync_recovery" if conv_id in _desynced_sessions else "interrupt_or_stop",
        )
        turn_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn_task
        # A replacement can start and finish while cancellation unwinds.
        if _turn_bind_epoch.get(conv_id, 0) != turn_epoch:
            return True
        if _active_turns.get(conv_id) is turn_task:
            _on_proxy_stream_end(conv_id)
            return True
        if conv_id in _interrupted_sessions:
            _interrupted_sessions.discard(conv_id)
            _append_cancellation_items(conv_id)
            # A turn torn down by desync recovery publishes a desync `failed`, so
            # its sub-agent must be reported FAILED, not a contradictory
            # `cancelled`, for the parent wake/result.
            if conv_id in _desynced_sessions:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="failed",
                    output="Error: sub-agent turn failed: runner turn-context desync.",
                )
            else:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="cancelled",
                    output=None,
                )
        return True

    async def _forward_harness_interrupt(conv_id: str, *, turn_epoch: int) -> int | None:
        """Best-effort POST ``{"type":"interrupt"}`` to a conversation's harness.

        Releases the harness's parked policy/tool future so its ``run_turn``
        unwinds. A dead or wedged harness logs and is swallowed — the
        runner-side floor does not depend on this succeeding.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param turn_epoch: Turn generation captured before resolving its harness.
        :returns: The harness response status, or ``None`` when forwarding failed.
        """
        if process_manager is None:
            return None
        try:
            harness_client = await process_manager.get_client(conv_id, "any")
            if _turn_bind_epoch.get(conv_id, 0) != turn_epoch:
                return None
            response = await harness_client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "interrupt"},
                # Bounded under the Omnigent server's 5s stop deadline.
                timeout=3.0,
            )
            return response.status_code
        except NoLiveHarnessError:
            _logger.debug(
                "Interrupt forward skipped for %s: no live harness",
                conv_id,
                extra={"session_id": conv_id},
            )
        except Exception:
            _logger.warning(
                "Interrupt forward to harness failed for %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )

    async def _cancel_inprocess_turn(
        conv_id: str, *, settle_grace_s: float = 0.0, require_stop_confirmation: bool = False
    ) -> Response | None:
        # Distinguish "no live turn" (absent) from a stream-mode turn (present as
        # the None sentinel — driven by the AP request's consumption of
        # proxy_stream, so the runner owns no cancellable Task). Both a live Task
        # and the sentinel have a live harness turn parked on a future, so the
        # interrupt must be forwarded for either.
        if conv_id not in _active_turns:
            return None
        target = _active_turns.get(conv_id)
        turn_epoch = _turn_bind_epoch.get(conv_id, 0)
        if isinstance(target, asyncio.Task) and target.done():
            # A done Task is a corpse, not a live turn. Leaving it wedges every
            # ``conv in _active_turns`` liveness check (the buffer gate would strand
            # later messages) — sweep it, tokens included.
            _sweep_dead_turn_slot(conv_id, target)
            return None
        with _interrupting_compaction(conv_id):
            if not require_stop_confirmation:
                _interrupted_sessions.add(conv_id)
            _invalidate_compaction_origin(conv_id)
            forward_status = await _forward_harness_interrupt(conv_id, turn_epoch=turn_epoch)
            if require_stop_confirmation:
                # Whether the stopped generation still owns the turn, and if so whether
                # its message may already be on its way to agy's harness.
                handoff = _turn_handoff_state.get(conv_id)
                handed_off = (
                    handoff[1]
                    if (
                        conv_id in _active_turns
                        and _active_turns.get(conv_id) is target
                        and not (isinstance(target, asyncio.Task) and target.done())
                        and _turn_bind_epoch.get(conv_id, 0) == turn_epoch
                        and handoff is not None
                        and handoff[0] == turn_epoch
                    )
                    else None
                )
                if forward_status is None or not 200 <= forward_status < 300:
                    if handed_off is False:
                        # The message has not reached the harness (on a fresh session it
                        # has no executor to stop yet): fence it so the pre-handoff guard
                        # drops it. agy itself is still unconfirmed idle, so report 503.
                        _interrupted_sessions.add(conv_id)
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "antigravity_native_interrupt_failed",
                            "detail": "agy's turn was not confirmed stopped.",
                        },
                    )
                if forward_status == 200:
                    # An accepted Antigravity input still in runner setup has not reached
                    # the executor the harness just confirmed idle. Fence that generation
                    # before returning success; its pre-handoff guard will drop the message.
                    if handed_off:
                        return JSONResponse(
                            status_code=503,
                            content={
                                "error": "antigravity_native_interrupt_failed",
                                "detail": "The accepted message may be reaching agy's harness.",
                            },
                        )
                    if handed_off is False:
                        _interrupted_sessions.add(conv_id)
                    return Response(status_code=204)
                if _turn_bind_epoch.get(conv_id, 0) != turn_epoch:
                    # A newer turn owns the history; do not attach the old stop to it.
                    return Response(status_code=204)
                if conv_id not in _active_turns or (
                    isinstance(target, asyncio.Task) and target.done()
                ):
                    # Its finalizer already ran before confirmation, including in stream mode.
                    _append_cancellation_items(conv_id)
                    return Response(status_code=204)
                _interrupted_sessions.add(conv_id)
            if _turn_bind_epoch.get(conv_id, 0) == turn_epoch:
                await _cancel_session_compaction(conv_id)
            # Floor: force-cancel the runner Task when we own one. In stream mode
            # there is no Task here — ``_resync_turn_state`` owns the sentinel pop,
            # and direct interrupt/stop callers rely on the forwarded interrupt
            # ending proxy_stream.
            if isinstance(target, asyncio.Task):
                if settle_grace_s > 0:
                    await asyncio.wait({target}, timeout=settle_grace_s)
                await _cancel_active_turn(conv_id, expected_task=target)
        return Response(status_code=204) if require_stop_confirmation else None

    async def _resync_turn_state(
        conv_id: str, reason: str, *, owner_response_id: str | None = None
    ) -> None:
        """Single ordered recovery entry for a harness↔runner desync.

        Marks the conversation desynced, clears the stale live-response marker,
        tears the wedged turn down, and either drains a buffered continuation or
        publishes one terminal desync ``failed``. Cancelling the turn unwinds
        ``run_turn``, releasing the harness's parked policy future in
        milliseconds instead of at ``_POLICY_EVAL_TIMEOUT_S``.

        Idempotent: ``_cancel_inprocess_turn`` no-ops with no turn in flight and
        ``_interrupted_sessions`` is the existing idempotency token, so a
        duplicate signal for the same wedged turn collapses to one recovery.

        Generation-ownership gate: a desync signal names the turn that produced
        it (its ``owner_response_id``). A delayed or duplicate signal from an
        OLD response must not cancel whichever newer turn is now active, so when
        ``owner_response_id`` is supplied and no longer matches the live
        response, this is a stale signal — no-op. Signals with no owning response
        (e.g. a conversation-level path) pass ``None`` and always recover.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param reason: Short machine reason for the desync, logged for ops.
        :param owner_response_id: The response id the signal belongs to; when it
            no longer matches ``_live_response_id[conv_id]`` a newer turn has
            taken over and the signal is ignored.
        """
        if owner_response_id is not None and _live_response_id.get(conv_id) != owner_response_id:
            _logger.debug(
                "resync for %s ignored: response %s superseded by %s",
                conv_id,
                owner_response_id,
                _live_response_id.get(conv_id),
                extra={"session_id": conv_id},
            )
            return
        _logger.warning(
            "resyncing turn state for %s: %s",
            conv_id,
            reason,
            extra={"session_id": conv_id},
        )
        _desynced_sessions.add(conv_id)
        # Capture entry epoch; an advance during teardown means a replacement ran.
        _entry_epoch = _turn_bind_epoch.get(conv_id, 0)
        # Release markers before any await so concurrent callers see no live turn.
        _release_live_turn_markers(conv_id)
        # Pre-claim terminal token for this epoch; authoritative decision re-made after teardown.
        if not _session_message_buffers.get(conv_id):
            _desync_terminalized[conv_id] = _entry_epoch
        # Stream-sentinel turns have no Task — pop synchronously so the gate doesn't stay stuck.
        stream_sentinel = conv_id in _active_turns and not isinstance(
            _active_turns.get(conv_id), asyncio.Task
        )
        if stream_sentinel:
            _active_turns.pop(conv_id, None)
            _release_taken_turn(conv_id)
            await _forward_harness_interrupt(conv_id, turn_epoch=_entry_epoch)
        else:
            await _cancel_inprocess_turn(conv_id)
        # Epoch advanced → a replacement ran (covers live-slot and empty-slot after teardown).
        _continuation_ran = _turn_bind_epoch.get(conv_id, 0) != _entry_epoch
        _has_buffer = bool(_session_message_buffers.get(conv_id))
        if not _continuation_ran and not _has_buffer:
            _publish_turn_status(
                conv_id,
                "failed",
                error={
                    "code": _RUNNER_TURN_CONTEXT_DESYNC_CODE,
                    "message": (
                        "The agent turn was interrupted by a harness desync and "
                        "could not be recovered. Please send your message again."
                    ),
                },
            )
        else:
            # A continuation owns the terminal status — release our claim (compare-and-pop
            # so a nested recovery's higher-epoch claim isn't accidentally stripped).
            if _desync_terminalized.get(conv_id) == _entry_epoch:
                _desync_terminalized.pop(conv_id, None)
            # Kick a continuation if none ran; a cancelled mid-drain turn doesn't schedule one.
            if _has_buffer and not _continuation_ran:
                try:
                    loop = asyncio.get_running_loop()
                    _cont = loop.create_task(_check_and_start_next_turn(conv_id))
                    _cont.add_done_callback(_background_tasks.discard)
                    _background_tasks.add(_cont)
                except RuntimeError:
                    pass

    def _recover_failed_tool_dispatch(
        dispatch_task: asyncio.Task[object], *, conv_id: str, response_id: str
    ) -> None:
        if dispatch_task.cancelled() or dispatch_task.exception() is None:
            return
        # Recovery can cancel a turn awaiting this dispatch task. Run it
        # independently so teardown cannot await or cancel itself.
        task = asyncio.create_task(
            _resync_turn_state(conv_id, "tool_dispatch_failed", owner_response_id=response_id)
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _resync_turn_state_on_delivery_failure(
        conv_id: str, response_id: str | None
    ) -> None:
        """``on_delivery_failure`` adapter binding the desync reason + owner.

        Carries the response id of the turn whose verdict delivery failed so a
        delayed or duplicate failure from an old response cannot cancel a newer
        active turn (the ownership gate in :func:`_resync_turn_state`).

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param response_id: The response id of the turn whose verdict delivery
            failed, or ``None`` if the eval fired before ``response.created``.
        """
        await _resync_turn_state(
            conv_id, "verdict_delivery_channel_dead", owner_response_id=response_id
        )

    async def _resync_turn_state_on_harness_respawn(
        conv_id: str, reason: str, replaced_response_id: str
    ) -> None:
        """``HarnessProcessManager`` respawn-hook adapter for ``_resync_turn_state``.

        A respawn while the replaced response is still bound is the deterministic respawn-desync:
        the inner generation dies with the subprocess and the slot is never cleaned.
        Recovering here collapses the window instead of waiting for the orphan backstop.

        Two gates keep it from cancelling a HEALTHY turn:

        1. ``conv_id in _active_turns`` — a respawn with no bound turn is a no-op.
        2. ``_live_response_id[conv_id] == replaced_response_id`` — the process
           manager only fires when the replaced process was mid-response, but by
           the time this runs the wedged turn may already have ended and a NEW
           turn bound under the same conversation (whose ``get_client`` triggered
           the respawn). Cancelling on the bare conversation would then clobber
           that new turn. Identity-match the replaced response so only the turn
           that actually lost its subprocess is torn down; a mismatch means the
           new turn owns the slot and must be left alone.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param reason: Machine reason from the process manager, e.g.
            ``"harness_respawn_model_switch"``.
        :param replaced_response_id: The in-flight response id of the process
            that was torn down, for identity-matching the bound turn.
        """
        if conv_id not in _active_turns:
            return
        # The identity match against the replaced response is enforced centrally
        # by ``_resync_turn_state``'s ownership gate — a fresh turn that took the
        # slot has a different live response id and is left alone.
        await _resync_turn_state(conv_id, reason, owner_response_id=replaced_response_id)

    # Test seams: the real signals originate in a harness verdict POST failure
    # and inside the process manager's get_client, neither scriptable in-process.
    app.state.resync_turn_state = _resync_turn_state
    app.state.resync_turn_state_on_harness_respawn = _resync_turn_state_on_harness_respawn
    app.state.on_proxy_stream_end = _on_proxy_stream_end
    # Test seam: bind a turn slot with a fresh (non-repeating) bind epoch, so a
    # test can simulate a same-id recreate binding a new lifetime's turn.
    app.state.begin_turn_slot = _begin_turn_slot
    # hasattr guard: alternate/stub process managers need not implement the hook
    # — they simply fall back to the orphan-callback backstop.
    if process_manager is not None and hasattr(process_manager, "set_respawn_hook"):
        process_manager.set_respawn_hook(_resync_turn_state_on_harness_respawn)

    async def _claude_prompt_bridge_dir(session_id: str) -> Path:
        """Resolve the bridge label before inspecting a native prompt."""
        from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client, session_id=session_id
        )
        return bridge_dir_for_bridge_id(bridge_id)

    async def _pending_claude_prompt_bridge_dir(session_id: str) -> Path | None:
        """Return the bridge whose question or approval currently owns input."""
        if _session_harness_name(session_id) != "claude-native":
            return None
        from omnigent.harnesses.claude_native.bridge import has_pending_user_prompt

        bridge_dir = await _claude_prompt_bridge_dir(session_id)
        if await asyncio.to_thread(has_pending_user_prompt, bridge_dir):
            return bridge_dir
        return None

    def _cancel_claude_prompt_waiter(session_id: str) -> None:
        """Discard waiting input before explicit terminal interruption or teardown."""
        _sign_in_holds.pop(session_id, None)
        # A refusal still streaming can no longer hold the cancelled turn's message.
        _turn_message_bodies.pop(session_id, None)
        waiter = _claude_prompt_waiters.pop(session_id, None)
        if waiter is not None or _session_harness_name(session_id) == "claude-native":
            # Cancel queued work even if the terminal control fails; restoring it
            # could restart work the user explicitly asked to stop.
            _session_message_buffers.pop(session_id, None)
        if waiter is not None:
            waiter.cancel()

    def _start_claude_prompt_waiter(session_id: str, bridge_dir: Path | None = None) -> None:
        """Resume the native FIFO after its prompt is answered, without a turn timeout."""
        existing = _claude_prompt_waiters.get(session_id)
        if existing is not None and not existing.done():
            return

        async def _wait_for_prompt() -> None:
            from omnigent.harnesses.claude_native.bridge import has_pending_user_prompt

            resolved_dir = bridge_dir
            warned = False
            try:
                while _session_message_buffers.get(session_id):
                    if session_id in _active_turns:
                        return
                    if _sign_in_hold_waiting(session_id):
                        await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
                        continue
                    if resolved_dir is None:
                        try:
                            resolved_dir = await _claude_prompt_bridge_dir(session_id)
                        except (httpx.HTTPError, RuntimeError, OSError):
                            # A failed lookup must not strand the queue; try again next poll.
                            if not warned:
                                warned = True
                                _logger.warning(
                                    "Failed to resolve the Claude bridge for %s; retrying",
                                    session_id,
                                    exc_info=True,
                                    extra={"session_id": session_id},
                                )
                            await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
                            continue
                    try:
                        pending = await asyncio.to_thread(has_pending_user_prompt, resolved_dir)
                    except (OSError, RuntimeError):
                        _logger.warning(
                            "Failed to inspect pending Claude prompt for %s; retrying",
                            session_id,
                            exc_info=True,
                            extra={"session_id": session_id},
                        )
                        pending = True
                    if not pending:
                        # A cancelled waiter must not abandon an ordered ingest ticket.
                        drain = asyncio.create_task(_check_and_start_next_turn(session_id))
                        _background_tasks.add(drain)
                        drain.add_done_callback(_background_tasks.discard)
                        await asyncio.shield(drain)
                        if session_id in _active_turns:
                            return
                    await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
            finally:
                if _claude_prompt_waiters.get(session_id) is asyncio.current_task():
                    _claude_prompt_waiters.pop(session_id, None)

        with scheduled_run_scope(None, session_id=session_id):
            waiter = asyncio.create_task(_wait_for_prompt(), name=f"claude-prompt-{session_id}")
        _claude_prompt_waiters[session_id] = waiter
        _background_tasks.add(waiter)
        waiter.add_done_callback(_background_tasks.discard)

    def _holds_for_sign_in(conv_id: str, error: Mapping[str, Any] | None) -> bool:
        """
        Return whether a turn's refusal should wait for a launcher sign-in instead of failing.

        Only a main-session Claude message that never reached the pane
        qualifies: the launcher in front of ``claude`` is showing a sign-in
        address, so the message can be sent unchanged once the person signs in.
        A sub-agent dispatch fails as before, since its launch bookkeeping
        times out on its own.

        :param conv_id: Session whose background turn was refused.
        :param error: The harness ``response.failed`` error.
        :returns: ``True`` when the message should be queued again and held.
        """
        if (
            error is None
            or error.get("code") != "databricks_sign_in_pending"
            or not error.get("undelivered")
            or _session_harness_name(conv_id) != "claude-native"
            or conv_id not in _turn_message_bodies
            or conv_id in _interrupted_sessions
            or _is_sub_agent_session(conv_id)
        ):
            return False
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            # A message the server queued too long ago fails while it can still be recorded.
            return time.monotonic() < _sign_in_hold_deadline(_turn_message_bodies[conv_id])
        if hold.holds >= _SIGN_IN_HOLD_MAX_REPEATS or time.monotonic() >= hold.deadline:
            # The wait ran out, or the pane kept asking after it looked signed in: this
            # refusal stands, and so do those of the messages queued during the wait.
            return False
        return True

    def _is_sub_agent_session(conv_id: str) -> bool:
        """Return whether *conv_id* runs a sub-agent dispatch rather than a main session."""
        snapshot = _session_snapshot_cache.get(conv_id)
        return (
            get_subagent_work(conv_id) is not None
            or conv_id in _child_session_parents
            or (snapshot is not None and snapshot.parent_session_id is not None)
        )

    def _hold_message_for_sign_in(conv_id: str, error: Mapping[str, Any]) -> None:
        """
        Queue a sign-in-refused message first again and pause the queue for the sign-in.

        The sign-in watcher releases the pause once the agent can take input,
        and the pending-prompt waiter then sends the queue in order.

        :param conv_id: Session whose message the launcher's sign-in refused.
        :param error: The harness refusal, carrying the sign-in title and link.
        """
        body = _turn_message_bodies[conv_id]
        history = _session_histories.get(conv_id)
        if history and history[-1].get("content") == body.get("content"):
            # The queue records the message again when it sends it.
            history.pop()
        _session_message_buffers.setdefault(conv_id, []).insert(0, body)
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            hold = _sign_in_holds[conv_id] = _SignInHold(deadline=_sign_in_hold_deadline(body))
        hold.holds += 1
        hold.waiting = True
        _logger.info(
            "Holding a message for %s until its Databricks sign-in completes (refusal %d)",
            conv_id,
            hold.holds,
            extra={"session_id": conv_id, "event_name": "native_input_held_for_sign_in"},
        )
        if hold.holds == 1:
            notice = asyncio.get_running_loop().create_task(
                _post_sign_in_hold_notice(conv_id, error), name=f"sign-in-hold-notice-{conv_id}"
            )
            _background_tasks.add(notice)
            notice.add_done_callback(_background_tasks.discard)
        _start_sign_in_watch(conv_id)

    def _message_held_for_sign_in(conv_id: str) -> bool:
        """Return whether a queued message waits on the session's sign-in, without resuming it."""
        hold = _sign_in_holds.get(conv_id)
        return hold is not None and hold.waiting

    def _claim_sign_in_release(conv_id: str) -> bool:
        """
        Return whether a held message is being sent without the person resending it.

        A message still waiting on the sign-in is claimed: only the watcher resumes it.
        One the expired wait already resent needs no claim.
        """
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            return False
        if hold.waiting:
            hold.releasing = True
            return True
        return hold.resent

    def _release_sign_in_hold(conv_id: str) -> None:
        """Resume a queue paused for a sign-in."""
        hold = _sign_in_holds.get(conv_id)
        if hold is not None:
            hold.waiting = False
            hold.releasing = False

    def _sign_in_hold_waiting(session_id: str) -> bool:
        """Return whether queued input still waits on a sign-in; an expired wait resumes."""
        hold = _sign_in_holds.get(session_id)
        if hold is None or not hold.waiting:
            return False
        if hold.releasing or time.monotonic() < hold.deadline:
            return True
        hold.waiting = False
        hold.resent = True
        _logger.warning(
            "Databricks sign-in for %s did not complete before its wait ran out; "
            "resending its message",
            session_id,
            extra={"session_id": session_id},
        )
        return False

    async def _check_and_start_next_turn(session_id: str) -> None:
        with scheduled_run_scope(None, session_id=session_id):
            await _drain_next_turn(session_id)

    async def _drain_next_turn(session_id: str) -> None:
        _seq = _ingest_next_seq.get(session_id, 0)
        _ingest_next_seq[session_id] = _seq + 1
        _cond = _ingest_cond.get(session_id)
        if _cond is None:
            _cond = asyncio.Condition()
            _ingest_cond[session_id] = _cond
        async with _cond:
            while _ingest_now_serving.get(session_id, 0) != _seq:
                await _cond.wait()
        try:
            if session_id in _active_turns:
                return

            buf = _session_message_buffers.get(session_id)
            if not buf:
                _rewake_parent_if_inbox_stranded(session_id)
                return

            if _sign_in_hold_waiting(session_id):
                _start_claude_prompt_waiter(session_id)
                return
            try:
                pending_bridge_dir = await _pending_claude_prompt_bridge_dir(session_id)
            except (httpx.HTTPError, RuntimeError, OSError):
                # Nothing else resumes this queue, so a failed pane check hands it to the
                # waiter, which retries until the check succeeds.
                _logger.warning(
                    "Failed to check the Claude prompt before sending queued input for %s; "
                    "retrying",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
                _start_claude_prompt_waiter(session_id)
                return
            # Stop/delete can clear the queue while the pane inspection is in flight.
            buf = _session_message_buffers.get(session_id)
            if not buf:
                return
            if pending_bridge_dir is not None:
                _start_claude_prompt_waiter(session_id, pending_bridge_dir)
                return

            # A buffered claude-sdk /compact must dispatch as its OWN turn: the
            # SDK runs native compaction only when /compact is the turn prompt,
            # but the default non-native drain coalesces the whole buffer and
            # dispatches only the last body — burying a /compact behind a later
            # message and silently no-opping it (the runner already returned 200,
            # so the server won't fall back). Drain one at a time (like native)
            # whenever a /compact is buffered, so each lands as its own turn.
            if _is_native_harness(session_id) or any(_is_sdk_compact_body(b) for b in buf):
                next_body = buf.pop(0)
                all_bodies = [next_body]
                if not buf:
                    _session_message_buffers.pop(session_id, None)
                _session_histories.setdefault(session_id, []).append(
                    _history_message_from_body(next_body)
                )
            else:
                all_bodies = list(buf)
                buf.clear()
                _session_message_buffers.pop(session_id, None)

                for body in all_bodies:
                    _session_histories.setdefault(session_id, []).append(
                        _history_message_from_body(body)
                    )
                next_body = all_bodies[-1]

            with scheduled_run_scope(_shared_scheduled_run(all_bodies), session_id=session_id):
                if _is_sdk_compact_body(next_body):
                    # This buffered /compact now dispatches as its own turn. Mirror the
                    # idle path: publish the spinner up front AND set the flag, so
                    # (a) the relay swallows the executor's own duplicate in_progress
                    # (single spinner), and (b) _on_proxy_stream_end publishes `failed`
                    # if the turn ends without a `response.compaction.completed` (a real
                    # executor path — the compaction-complete event can be None) rather
                    # than stranding the spinner. The prior turn has ended, so showing
                    # "Compacting…" now is accurate.
                    _publish_event(
                        session_id,
                        {"type": "response.compaction.in_progress", "task_id": session_id},
                    )
                    _sdk_compact_inprogress.add(session_id)
                _begin_turn_slot(session_id, next_body, inputs=all_bodies)
                _publish_turn_status(session_id, "running")
                _turn_task = asyncio.create_task(
                    _run_turn_bg(next_body, session_id),
                    name=f"turn-cont-{session_id}",
                )
                _active_turns[session_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)
        finally:
            async with _cond:
                _ingest_now_serving[session_id] = _seq + 1
                _cond.notify_all()

    app.state.check_and_start_next_turn = _check_and_start_next_turn

    async def _post_subagent_wake_notice(
        parent_id: str,
        notice: str,
        child_id: str,
        created_by: str | None,
        *,
        delivery: _InboxWakeDelivery,
    ) -> None:
        if delivery.deadline is None:
            outcome = await _post_subagent_wake(
                server_client,
                parent_id,
                notice,
                created_by=created_by,
                stable_id=delivery.stable_id,
            )
        else:
            outcome = await _post_subagent_wake(
                server_client,
                parent_id,
                notice,
                created_by=created_by,
                stable_id=delivery.stable_id,
                deadline=delivery.deadline,
                eligible=delivery.eligible,
                question_wake=delivery.question_wake,
            )
        # A delayed reply from an older episode must not clear its recovery wake.
        if _stranded_wake_kinds.get(parent_id) is not delivery:
            return
        if outcome is WakeOutcome.INELIGIBLE:
            inbox = _session_inboxes.get(parent_id)
            if delivery.question_wake is not None and inbox is not None:
                items = [inbox.get_nowait() for _ in range(inbox.qsize())]
                for item in items:
                    if not (
                        item.get("type") == "child_question"
                        and item.get("generation") == delivery.question_wake.generation
                        and item.get("conversation_id") == delivery.question_wake.conversation_id
                        and item.get("elicitation_id") == delivery.question_wake.elicitation_id
                    ):
                        inbox.put_nowait(item)
            question = _latest_child_questions.get(parent_id)
            if (
                delivery.question_wake is not None
                and question is not None
                and question["generation"] == delivery.question_wake.generation
            ):
                _latest_child_questions.pop(parent_id, None)
            _subagent_wake_pending.discard(parent_id)
            _stranded_wake_parents.discard(parent_id)
            _stranded_wake_kinds.pop(parent_id, None)
            _schedule_latest_inbox_wake(parent_id)
            return
        if outcome is WakeOutcome.NOT_RUN and created_by is not None:
            # No turn will start to clear the pending flag, so clear it here, settle the
            # status the wake left, and announce any result another actor is still waiting on.
            _subagent_wake_pending.discard(parent_id)
            _stranded_wake_parents.discard(parent_id)
            _stranded_wake_kinds.pop(parent_id, None)
            _wake_not_run_actors.setdefault(parent_id, set()).add(created_by)
            # Scheduled before the status, as at turn end, so headless clients don't stop early.
            _schedule_latest_inbox_wake(parent_id)
            if parent_id not in _active_turns:
                waiting = (
                    _parent_has_running_children(parent_id) or parent_id in _subagent_wake_pending
                )
                _publish_turn_status(parent_id, "waiting" if waiting else "idle")
        elif outcome is not WakeOutcome.FAILED:
            _stranded_wake_parents.discard(parent_id)
            _stranded_wake_kinds.pop(parent_id, None)
            if delivery.is_rewake:
                _last_rewake_notice[parent_id] = delivery.notice_key
        else:
            _subagent_wake_pending.discard(parent_id)
            _stranded_wake_parents.add(parent_id)
            _logger.warning(
                "Sub-agent wake POST failed for parent=%s child=%s after %d attempt(s); "
                "result remains in the parent inbox; the wake will be re-attempted "
                "on a periodic pass, tunnel reconnect, or parent turn",
                parent_id,
                child_id,
                _WAKE_POST_MAX_ATTEMPTS,
                extra={"session_id": runner_primary_session_id()},
            )

    def _schedule_inbox_wake(
        session_id: str,
        notice_for_pending: Callable[[int], str],
        *,
        source_id: str,
        trigger_id: str,
        created_by: str | None,
        is_rewake: bool = False,
        deadline: float | None = None,
        eligible: Callable[[], bool] | None = None,
        question_wake: ChildQuestionWake | None = None,
    ) -> None:
        inbox = _session_inboxes.get(session_id)
        if inbox is None:
            return
        if session_id in _subagent_wake_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        pending = inbox.qsize()
        notice = notice_for_pending(pending)
        notice_key = f"{notice}:{pending}"
        # Reconnecting retries a failed wake's kind, even when its caller uses the default.
        previous = _stranded_wake_kinds.get(session_id)
        if is_rewake and notice_key == _last_rewake_notice.get(session_id):
            return
        if previous and previous.trigger_id == trigger_id and not is_rewake:
            delivery = previous
        else:
            # Recovery is a new delivery episode; reconnect retries keep this identity.
            generation = f"recovery:{uuid.uuid4().hex}" if is_rewake else "False:0"
            delivery = _InboxWakeDelivery(
                trigger_id=trigger_id,
                stable_id=uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"inbox-wake:{session_id}:{trigger_id}:{generation}",
                ).hex,
                is_rewake=is_rewake,
                notice_key=notice_key,
                deadline=deadline,
                eligible=eligible,
                question_wake=question_wake,
            )
        _subagent_wake_pending.add(session_id)
        _stranded_wake_kinds[session_id] = delivery
        _wake_task = loop.create_task(
            _post_subagent_wake_notice(
                session_id,
                notice,
                source_id,
                created_by,
                delivery=delivery,
            )
        )
        _wake_task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(_wake_task)

    def _schedule_question_wake(
        parent_id: str, question: dict[str, Any], *, is_rewake: bool = False
    ) -> None:
        if not child_questions_stamp() or question["parent_deadline"] <= time.time():
            return
        _schedule_inbox_wake(
            parent_id,
            lambda _pending: (
                f"[System: child {question['conversation_id']} asks a question. "
                "Read sys_read_inbox, then use sys_session_answer_question to answer "
                "or pass_up to the human before parent_deadline.]"
            ),
            source_id=question["conversation_id"],
            trigger_id=f"child_question:{question['generation']}",
            created_by=None,
            is_rewake=is_rewake,
            deadline=question["parent_deadline"],
            eligible=child_questions_stamp,
            question_wake=ChildQuestionWake(
                conversation_id=question["conversation_id"],
                elicitation_id=question["elicitation_id"],
                generation=question["generation"],
                expires_at=question["parent_deadline"],
            ),
        )

    def _schedule_subagent_wake(entry: _SubagentWorkEntry, *, is_rewake: bool = False) -> None:
        if entry.parent_session_id == entry.child_session_id:
            return
        if not subagent_needs_inbox_wake(entry):
            return
        _schedule_inbox_wake(
            entry.parent_session_id,
            lambda _pending: _format_subagent_wake_notice(
                agent=entry.agent,
                title=entry.title,
                status=entry.status,
                pending=None,
            ),
            source_id=entry.child_session_id,
            trigger_id=f"subagent:{entry.work_id}:{entry.status}",
            created_by=entry.created_by,
            is_rewake=is_rewake,
        )

    def _schedule_async_result_wake(session_id: str, *, is_rewake: bool = False) -> None:
        latest = _latest_async_results.get(session_id)
        if latest is None:
            return
        _finished_at, handle_id, tool_name, status, dispatch_actor = latest
        _schedule_inbox_wake(
            session_id,
            lambda _pending: _format_async_result_wake_notice(
                handle_id=handle_id, tool_name=tool_name, status=status, pending=None
            ),
            source_id=handle_id,
            trigger_id=f"async:{handle_id}:{status}",
            # the wake is the dispatching turn's
            # actor's; without one the server would attribute it to the session owner.
            created_by=dispatch_actor,
            is_rewake=is_rewake,
        )

    def _unread_inbox_handle_ids(session_id: str) -> set[str]:
        inbox = _session_inboxes.get(session_id)
        if inbox is None:
            return set()
        # asyncio.Queue has no peek; cycling it without awaiting keeps its order.
        items = [inbox.get_nowait() for _ in range(inbox.qsize())]
        for item in items:
            inbox.put_nowait(item)
        return {
            handle_id
            for item in items
            if isinstance(
                handle_id := item.get("generation")
                if item.get("type") == "child_question"
                else item.get("handle_id"),
                str,
            )
        }

    def _parent_has_running_children(session_id: str) -> bool:
        return any(
            (entry := _subagent_work_by_child.get(child_id)) is not None
            and entry.status in ("launching", "running", "waiting")
            for child_id in _subagent_work_by_parent.get(session_id, set())
        )

    def _schedule_latest_inbox_wake(session_id: str, *, is_rewake: bool = False) -> None:
        # Only a completion still waiting in the inbox is worth announcing.
        unread = _unread_inbox_handle_ids(session_id)
        question = _latest_child_questions.get(session_id)
        if (
            question is not None
            and child_questions_stamp()
            and question["generation"] in unread
            and question["parent_deadline"] > time.time()
        ):
            _schedule_question_wake(session_id, question, is_rewake=is_rewake)
            return
        _latest_child_questions.pop(session_id, None)
        latest_async = _latest_async_results.get(session_id)
        if latest_async is not None and latest_async[1] not in unread:
            _latest_async_results.pop(session_id, None)
            latest_async = None
        # skip results whose wake was not run, and
        # announce the newest unread result of an actor who can still edit instead.
        not_run_actors = _wake_not_run_actors.get(session_id, set())
        if not_run_actors:
            by_handle = _async_results_by_handle.get(session_id, {})
            latest_async = max(
                (
                    result
                    for handle, result in by_handle.items()
                    if handle in unread and result[4] not in not_run_actors
                ),
                default=None,
                key=lambda result: result[0],
            )
            if latest_async is not None:
                _latest_async_results[session_id] = latest_async
        latest_work = latest_wake_eligible_subagent_work(
            [
                entry
                for entry in [
                    *list_subagent_work(session_id),
                    *undrained_refused_retries(session_id),
                ]
                if entry.delivered
                and entry.child_session_id in unread
                and entry.created_by not in not_run_actors
            ]
        )
        if latest_async is not None and (
            latest_work is None or latest_async[0] >= (latest_work.completed_at or 0.0)
        ):
            _schedule_async_result_wake(session_id, is_rewake=is_rewake)
        elif latest_work is not None:
            _schedule_subagent_wake(latest_work, is_rewake=is_rewake)

    def _wake_on_async_result(
        session_id: str,
        handle_id: str,
        tool_name: str,
        status: str,
        *,
        created_by: str | None = None,
    ) -> None:
        _latest_async_results[session_id] = (
            time.time(),
            handle_id,
            tool_name,
            status,
            created_by,
        )
        by_handle = _async_results_by_handle.setdefault(session_id, {})
        unread = _unread_inbox_handle_ids(session_id)
        for read_handle in [handle for handle in by_handle if handle not in unread]:
            del by_handle[read_handle]
        by_handle[handle_id] = _latest_async_results[session_id]
        if session_id in _active_turns:
            # The running turn may drain the result itself; its end decides.
            _deferred_async_result_wakes.add(session_id)
            return
        _schedule_async_result_wake(session_id)

    # reachable like check_and_start_next_turn.
    app.state.wake_on_async_result = _wake_on_async_result

    def _rewake_parent_if_inbox_stranded(parent_session_id: str) -> None:
        inbox = _session_inboxes.get(parent_session_id)
        drained = inbox is None or inbox.empty()
        deferred_async_wake = parent_session_id in _deferred_async_result_wakes
        _deferred_async_result_wakes.discard(parent_session_id)
        if drained:
            # A drained inbox ends the stranding episode, so the recorded
            # re-wake no longer describes outstanding work; forget it or a
            # later episode's matching notice is wrongly deduped.
            _last_rewake_notice.pop(parent_session_id, None)
            _stranded_wake_parents.discard(parent_session_id)
            _stranded_wake_kinds.pop(parent_session_id, None)
        # A parent whose wake POST exhausted its retries has no pending flag,
        # but its inbox still holds an undelivered result — rescue it too.
        stranded_retry = parent_session_id in _stranded_wake_parents
        if (
            parent_session_id not in _subagent_wake_pending
            and not stranded_retry
            and not deferred_async_wake
        ):
            return
        _subagent_wake_pending.discard(parent_session_id)
        _stranded_wake_parents.discard(parent_session_id)
        if drained:
            return
        _schedule_latest_inbox_wake(parent_session_id, is_rewake=True)

    def _retry_stranded_wake_pass() -> None:
        if _shutting_down.is_set():
            return
        for parent_id in list(_stranded_wake_parents):
            _stranded_wake_parents.discard(parent_id)
            inbox = _session_inboxes.get(parent_id)
            if inbox is None or inbox.empty():
                _stranded_wake_kinds.pop(parent_id, None)
                continue
            # Keep the failed trigger's identity across periodic and reconnect retries.
            _schedule_latest_inbox_wake(parent_id)

    async def _retry_stranded_wakes_soon() -> None:
        # Reconnect rounds reuse failed deliveries; periodic reconciliation
        # remains the backstop after these paced rounds are exhausted.
        for delay_s in _STRANDED_WAKE_RETRY_DELAYS_S:
            await _subagent_work._wake_retry_sleep(delay_s)
            if not _stranded_wake_parents:
                return
            _retry_stranded_wake_pass()

    def _retry_stranded_wakes() -> None:
        # A wake POST that exhausted its bounded retries (the server was down
        # when the child finished) left the result in the parent's inbox with
        # nothing scheduled to re-deliver it — the wake is the sole delivery
        # signal for an idle parent. The tunnel just reconnected, so the
        # server is reachable again: re-attempt one wake per stranded parent
        # whose inbox still holds results.
        if not _stranded_wake_parents:
            return
        if _stranded_wake_retry_task and not _stranded_wake_retry_task[0].done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        _retry_task = loop.create_task(_retry_stranded_wakes_soon())
        _stranded_wake_retry_task[:] = [_retry_task]

        def _clear_retry_refs(task: asyncio.Task[None]) -> None:
            _background_tasks.discard(task)
            if _stranded_wake_retry_task and _stranded_wake_retry_task[0] is task:
                _stranded_wake_retry_task.clear()
            # Surface an unexpected failure instead of a GC-time warning;
            # recovery degrades to the next reconnect or explicit parent turn.
            if not task.cancelled() and task.exception() is not None:
                _logger.warning(
                    "Stranded sub-agent wake retry loop failed: %r",
                    task.exception(),
                    extra={"session_id": runner_primary_session_id()},
                )

        _retry_task.add_done_callback(_clear_retry_refs)
        _background_tasks.add(_retry_task)

    def _mark_subagent_terminal_and_wake(
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        only_if_work_id: str | None = None,
        confirmed_completion: bool = False,
        confirmed_cancellation: bool = False,
        turn: int | str | None = None,
        own_entry: bool = False,
        taken_by: str | None = None,
        report_id: str | None = None,
    ) -> _SubagentDeliveryAck:
        # A retried report an earlier dispatch already took must not settle this one.
        if (stale := stale_message_turn_ack(child_session_id, turn, taken_by)) is not None:
            return stale
        if own_entry:
            # A refused turn's retry settles none of the child's later dispatches: see the route.
            ack = deliver_refused_retry(child_session_id, status, output)
        else:
            ack = mark_subagent_work_terminal(
                child_session_id,
                status=status,
                output=output,
                only_if_work_id=only_if_work_id,
                confirmed_completion=confirmed_completion,
                confirmed_cancellation=confirmed_cancellation,
            )
        # An own entry that didn't reach the parent keeps its refusal, for the next retry.
        if ack.delivered or (ack.entry is not None and not own_entry):
            note_message_turn_ended(
                child_session_id, turn, ack.entry.work_id if ack.entry is not None else None
            )
        # A dispatch that took the report, delivered yet or not, or its own entry that
        # delivered it, answers the report's repeat.
        if report_id is not None and ack.entry is not None and (ack.delivered or not own_entry):
            note_report_taken(child_session_id, ("report", report_id), ack.entry.work_id)
        if ack.entry is not None and ack.delivered_now:
            _schedule_subagent_wake(ack.entry)
        if child_session_id in _message_send_holds:
            # A message send to this child is in flight: it may deliver this as its reply,
            # unless the report is bound to one dispatch.
            hold_turn_report(
                child_session_id,
                ack,
                status=status,
                turn=turn if only_if_work_id is None else None,
                replay=functools.partial(
                    _mark_subagent_terminal_and_wake,
                    child_session_id,
                    status=status,
                    output=output,
                    confirmed_completion=confirmed_completion,
                    confirmed_cancellation=confirmed_cancellation,
                    report_id=report_id,
                ),
            )
        return ack

    # Seam for the entrypoint's launch reaper (and tests): terminal delivery
    # that also schedules the parent wake POST, not just the inbox insert.
    app.state.mark_subagent_terminal_and_wake = _mark_subagent_terminal_and_wake

    _subagent_recovery = build_subagent_recovery(
        app,
        _background_tasks=_background_tasks,
        _schedule_subagent_wake=_schedule_subagent_wake,
        _session_inboxes=_session_inboxes,
        _session_snapshot=_session_snapshot,
        _session_sub_agent_names=_session_sub_agent_names,
        _subagent_recovery_tasks=_subagent_recovery_tasks,
        server_client=server_client,
        retry_stranded_wakes=_retry_stranded_wake_pass,
    )
    _cancel_subagent_recovery = _subagent_recovery.cancel_subagent_recovery
    _deliver_retained_subagent_results = _subagent_recovery.deliver_retained_subagent_results
    _ensure_subagent_work_entry = _subagent_recovery.ensure_subagent_work_entry
    _parent_is_nested_subagent = _subagent_recovery.parent_is_nested_subagent
    _recover_sub_agent_name = _subagent_recovery.recover_sub_agent_name
    _recover_undrained_subagent_results = _subagent_recovery.recover_undrained_subagent_results
    _start_subagent_recovery = _subagent_recovery.start_subagent_recovery

    def _subagent_work_id_for_session(conv_id: str) -> str | None:
        entry = get_subagent_work(conv_id)
        return entry.work_id if entry is not None else None

    def _has_live_or_arriving_turn(conv_id: str) -> bool:
        """Whether a turn holds the session, or a message is still being taken in for one."""
        return _has_live_turn(conv_id) or _ingest_next_seq.get(conv_id, 0) != (
            _ingest_now_serving.get(conv_id, 0)
        )

    _native_interrupt_runner = NativeInterruptRunner(
        server_client=server_client,
        resource_registry=resource_registry,
        publish_event=_publish_event,
        mark_subagent_terminal_and_wake=_mark_subagent_terminal_and_wake,
        session_sub_agent_names=_session_sub_agent_names,
        codex_bridge_state_for_session=_codex_native_bridge_state_and_dir_for_session,
        client_safe_error_detail=_client_safe_error_detail,
        logger=_logger,
        subagent_work_id_for_session=_subagent_work_id_for_session,
        has_live_turn=_has_live_or_arriving_turn,
        turn_is_live=_has_live_turn,
        cached_bridge_dir=lambda conv_id: (
            None
            if (binding := _session_comment_relays.get(conv_id)) is None
            else binding.bridge_dir
        ),
    )

    def _discard_comment_relay(session_id: str, relay: ClaudeNativeToolRelay) -> None:
        """Unbind and close *relay*, unless another path already replaced it.

        Removal is by relay instance rather than by session id: a
        replacement installed while the caller was working owns the entry
        and has already closed *relay*, so popping the key would tear down
        the newer relay instead of the intended one.

        :param session_id: Session/conversation id the relay was bound to.
        :param relay: The relay instance the caller installed.
        :returns: None.
        """
        binding = _session_comment_relays.get(session_id)
        if binding is None or binding.relay is not relay:
            return
        del _session_comment_relays[session_id]
        relay.close()

    async def _ensure_comment_relay_started(
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
        effective_spec_entry: _SpecEntry | None = None,
        memory_suppressed: bool | None = None,
        bridge_owner_session_ids: frozenset[str] | None = None,
    ) -> None:
        import json as _json

        from omnigent.harnesses.claude_native.bridge import (
            BRIDGE_ID_LABEL_KEY,
            TOOLS_CHANGED_READY_TIMEOUT_S,
            ClaudeBridgeNotReady,
            bridge_dir_for_bridge_id,
            post_tools_changed,
            relay_caller_thread_id,
            start_tool_relay,
        )

        workflows_enabled = await server_workflows_enabled(server_client)

        try:
            spec_entry = (
                effective_spec_entry
                if effective_spec_entry is not None
                else await _resolve_session_spec_entry(session_id)
            )
        except OmnigentError:
            # Resolution failed; this is not the same as a session that
            # resolves to no spec. A relay already serving the session was
            # built from a real spec, so replacing it with the fallback
            # surface would withdraw spec-gated tools the agent does grant.
            # Keep it: once resolution recovers, the resolved spec differs
            # from the stored one and the relay rebuilds then.
            binding = _session_comment_relays.get(session_id)
            if (
                binding is not None
                and binding.workflows_enabled == workflows_enabled
                and binding.child_questions_available == child_questions_stamp()
                and (memory_suppressed is None or binding.memory_suppressed == memory_suppressed)
            ):
                return
            spec_entry = binding.spec_entry if binding is not None else None

        # The bridge dir, when the caller pinned it down or handed over the
        # labels it comes from. Deriving it any other way costs a server
        # round trip, which a session whose agent has not changed must not
        # pay on every turn.
        known_bridge_dir: Path | None = None
        if explicit_bridge_dir is not None:
            known_bridge_dir = explicit_bridge_dir
        elif bridge_id is not None:
            known_bridge_dir = bridge_dir_for_bridge_id(bridge_id or session_id)
        elif session_labels is not None:
            known_bridge_dir = bridge_dir_for_bridge_id(
                session_labels.get(BRIDGE_ID_LABEL_KEY) or session_id
            )

        from omnigent.runner.chrome_browser_agent import HOST_CHROME_BROWSER_TOOLS
        from omnigent.runner.chrome_browser_agent_routing import host_chrome_browser_enabled

        host_chrome = await host_chrome_browser_enabled(
            server_client,
            _unwrap_spec_entry(spec_entry),
            harness=_session_harness_name(session_id),
        )
        # Same agent and no bridge hint to check against: skip the lookup that
        # would cost a server round trip. This rests on a bridge id only ever
        # being reassigned alongside the agent (a native-harness-family
        # switch), which the spec comparison already caught. The callers that
        # can reassign it independently — the terminal-launch and per-harness
        # startup paths — all pass a bridge hint and take the branch below.
        current = _session_comment_relays.get(session_id)
        if memory_suppressed is None:
            cached_spec = _unwrap_spec_entry(spec_entry)
            memory_suppressed = (
                current.memory_suppressed
                if current is not None
                else bool(cached_spec is not None and cached_spec.memory_opted_out)
            )
        if (
            current is not None
            and current.spec_entry is spec_entry
            and current.workflows_enabled == workflows_enabled
            and current.routing_available == routing_stamp()
            and current.child_questions_available == child_questions_stamp()
            and current.host_chrome == host_chrome
            and current.memory_suppressed == memory_suppressed
            and known_bridge_dir is None
        ):
            return

        bridge_dir = known_bridge_dir
        if bridge_dir is None:
            bridge_dir = bridge_dir_for_bridge_id(
                await _claude_native_bridge_id_with_optional_labels(
                    server_client=server_client,
                    session_id=session_id,
                    session_labels=session_labels,
                )
                or session_id
            )

        # Re-read after the awaits above: a concurrent caller may have
        # installed a relay that already matches the current agent.
        current = _session_comment_relays.get(session_id)
        if (
            current is not None
            and current.spec_entry is spec_entry
            and current.workflows_enabled == workflows_enabled
            and current.routing_available == routing_stamp()
            and current.child_questions_available == child_questions_stamp()
            and current.host_chrome == host_chrome
            and current.memory_suppressed == memory_suppressed
            and current.bridge_dir == bridge_dir
        ):
            return

        from omnigent.runner.tool_dispatch import (
            build_native_relay_tool_schemas,
            filter_workflow_tool_schemas,
        )
        from omnigent.spec.types import MEMORY_TOOL_NAMES

        relay_spec = _unwrap_spec_entry(spec_entry)
        if relay_spec is not None:
            from omnigent.memory_availability import (
                with_authored_memory_tools,
                without_memory_tools,
            )

            if memory_suppressed:
                relay_spec = without_memory_tools(relay_spec)
            elif relay_spec.memory_opted_out and relay_spec.memory_preference_available:
                relay_spec = with_authored_memory_tools(relay_spec)
        relay_routing = routing_stamp()
        relay_child_questions = child_questions_stamp()
        relay_schemas: list[_JsonObject] = filter_workflow_tool_schemas(
            build_native_relay_tool_schemas(relay_spec),
            enabled=workflows_enabled,
        )
        from omnigent.tools.browser_agent_tools import filter_native_relay_browser_tools

        relay_schemas = await filter_native_relay_browser_tools(
            relay_schemas,
            session_id=session_id,
            server_client=server_client,
            session_labels=session_labels,
            host_chrome_tools=HOST_CHROME_BROWSER_TOOLS if host_chrome else None,
        )
        # Only the runner's built-ins can receive native memory permissions.
        managed_memory_tools = MEMORY_TOOL_NAMES.intersection(s["name"] for s in relay_schemas)
        if relay_spec is not None and relay_spec.mcp_servers:
            # Native terminals consume the persistent relay, not per-turn schemas.
            mcp = await ProxyMcpManager(session_id, server_client).schemas_for(relay_spec)
            managed_memory_tools = managed_memory_tools.difference(mcp.tool_names)
            relay_schemas.extend(mcp.schemas)
            for service, error in mcp.failures.items():
                _logger.warning(
                    "Native relay MCP %r unavailable: %s",
                    service,
                    error,
                    extra={"session_id": session_id},
                )
            current = _session_comment_relays.get(session_id)
            if (
                current is not None
                and current.spec_entry is spec_entry
                and current.workflows_enabled == workflows_enabled
                and current.routing_available == routing_stamp()
                and current.child_questions_available == child_questions_stamp()
                and current.host_chrome == host_chrome
                and current.memory_suppressed == memory_suppressed
                and current.bridge_dir == bridge_dir
            ):
                return

        _captured_session_id = session_id
        # ponytail: one lock per relay; split by path only if recovery contention matters.
        _native_file_changes_lock = asyncio.Lock()

        async def _relay_tool_executor(
            name: str,
            arguments: _JsonObject,
        ) -> _JsonObject:
            caller_session_id = _captured_session_id
            # A Codex side chat shares its parent's relay; it messages as its own session.
            # The lookup reads the forwarder's verified registration state only,
            # so unmapped threads and ordinary sub-agents keep the parent here.
            if name == "sys_session_message" and (thread_id := relay_caller_thread_id()):
                from omnigent.harnesses.codex_native.side_chat import (
                    side_chat_session_for_thread,
                )

                caller_session_id = (
                    await side_chat_session_for_thread(_captured_session_id, thread_id)
                    or caller_session_id
                )
            result_str = await ProxyMcpManager(
                caller_session_id,
                server_client,
                publish_event=_publish_event,
                execution_registry=mcp_execution_registry,
                reattach_client_factory=mcp_reattach_client_factory,
                compaction_admission_guard=_compaction_origin_guard(caller_session_id),
                turn_context=_live_mcp_turns.get(caller_session_id),
                factory_role_automation=_factory_role_automation(_captured_session_id),
            ).call_tool(relay_spec, name, arguments)
            try:
                return cast(_JsonObject, _json.loads(result_str))
            except _json.JSONDecodeError:
                return {"result": result_str}

        async def _observe_native_file_changes(payload: _JsonObject) -> None:
            """Record native file-mutating tool calls in the session's registry.

            Non-git workspaces track changes only through
            ``FilesystemRegistry.record_change``, which the runner's
            ``sys_os_write``/``sys_os_edit`` dispatch calls; a native harness
            writing through its own tools (Claude Code's ``Write``/``Edit``)
            never reaches it, so ``GET .../changes`` stayed empty. The relay's
            ``/hook/observe-tool`` delivers every PostToolUse event here so
            those writes are recorded too. Best-effort: failures are logged
            and never surface to the hook.

            :param payload: Hook JSON object from ``/hook/observe-tool``.
            """
            from omnigent.runner.native_file_observer import (
                native_file_changes,
                resolve_native_original,
            )
            from omnigent.runner.slow_io import run_slow_io
            from omnigent.runner.tool_dispatch import _maybe_signal_changed_files

            async def _read_text(path: str) -> str | None:
                environment = resource_registry.resolve_environment(
                    _captured_session_id, "default", relay_spec
                )
                result = await environment.read(path, max_bytes=1_048_576, regular_only=True)
                content = result.get("content")
                return content if not result.get("error") and isinstance(content, str) else None

            async def _read_edited_text(path: str) -> str | None:
                try:
                    return await _read_text(path)
                except Exception:
                    _logger.debug(
                        "could not read %r after a native edit",
                        path,
                        exc_info=True,
                        extra={"session_id": _captured_session_id},
                    )
                    return None

            try:
                changes = native_file_changes(payload)
                if not changes:
                    return
                registry = await _resolve_session_fs_registry(_captured_session_id)
                if registry is None:
                    return
                async with _native_file_changes_lock:
                    for change in changes:
                        try:
                            if registry.needs_snapshot(change.path):
                                current = (
                                    await _read_text(change.move_path or change.path)
                                    if change.patch is not None
                                    else None
                                )
                                original = await run_slow_io(
                                    resolve_native_original, change, current
                                )
                                if original is not None:
                                    registry.seed_snapshot(
                                        change.path, original, session_id=_captured_session_id
                                    )
                        except Exception:
                            _logger.warning(
                                "native original recovery failed for session=%s path=%r",
                                _captured_session_id,
                                change.path,
                                exc_info=True,
                                extra={"session_id": _captured_session_id},
                            )
                        await registry.record_tracked_change(
                            change.path,
                            change.operation,
                            _captured_session_id,
                            functools.partial(_read_edited_text, change.path),
                        )
                _maybe_signal_changed_files(
                    _captured_session_id,
                    _publish_event,
                    now=asyncio.get_running_loop().time(),
                )
            except Exception:
                _logger.warning(
                    "native file-change recording failed for session=%s",
                    _captured_session_id,
                    exc_info=True,
                    extra={"session_id": _captured_session_id},
                )

        # Checked here, after the last await and right before the writes below, so
        # nothing can take the bridge between the check and the publication.
        if bridge_owner_session_ids is not None and _bridge_names_other_session(
            bridge_dir, bridge_owner_session_ids
        ):
            _logger.info(
                "Skipped the tool relay publish: the bridge serves another session: session=%s",
                session_id,
                extra={"session_id": session_id},
            )
            return

        try:
            if current is not None and current.bridge_dir == bridge_dir:
                # Native policy hooks can cache the relay URL/token at startup.
                relay = current.relay
                relay.update_tools(
                    relay_schemas, _relay_tool_executor, managed_memory_tools=managed_memory_tools
                )
            else:
                with scheduled_run_scope(None, session_id=session_id):
                    relay = start_tool_relay(
                        bridge_dir=bridge_dir,
                        tools=relay_schemas,
                        managed_memory_tools=managed_memory_tools,
                        tool_executor=_relay_tool_executor,
                        loop=asyncio.get_running_loop(),
                        policy_client=server_client,
                        session_id=session_id,
                        file_change_observer=_observe_native_file_changes,
                        # Its executor is ProxyMcpManager.call_tool.
                        ask_only_calls=True,
                    )
        except (OSError, RuntimeError):
            _logger.warning(
                "Failed to start comment relay for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return
        superseded = _session_comment_relays.get(session_id)
        _session_comment_relays[session_id] = _CommentRelayBinding(
            relay=relay,
            spec_entry=spec_entry,
            bridge_dir=bridge_dir,
            workflows_enabled=workflows_enabled,
            memory_suppressed=memory_suppressed,
            routing_available=relay_routing,
            child_questions_available=relay_child_questions,
            host_chrome=host_chrome,
        )
        # Close last: the new advertisement is already written, and
        # ClaudeNativeToolRelay.close only unlinks a tool_relay.json that
        # still points at the relay being closed, so a shared bridge dir
        # keeps the new file.
        if superseded is not None and superseded.relay is not relay:
            superseded.relay.close()

        async def _notify_tools_changed() -> None:
            from threading import Event

            cancelled = Event()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + TOOLS_CHANGED_READY_TIMEOUT_S
            try:
                while True:
                    try:
                        await _BRIDGE_NOTIFICATIONS.run(
                            post_tools_changed, bridge_dir, timeout_s=0.0, cancelled=cancelled
                        )
                        break
                    except ClaudeBridgeNotReady:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise
                        await asyncio.sleep(min(0.05, remaining))
            except (RuntimeError, OSError):
                # Fire-and-forget below, so anything escaping here resurfaces as
                # an unretrieved task exception at ERROR. Re-advertising the tool
                # list is best-effort; a stale list costs one turn, a dead task
                # loop costs the session.
                _logger.debug(
                    "tools-changed notification skipped for session=%s (bridge server not ready)",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            finally:
                # Cancelling an executor future does not stop its worker thread.
                cancelled.set()

        if await_notify:
            await _notify_tools_changed()
        else:
            with scheduled_run_scope(None, session_id=session_id):
                _notify_task = asyncio.create_task(
                    _notify_tools_changed(), name=f"tools-changed:{session_id}"
                )
            _background_tasks.add(_notify_task)
            _notify_task.add_done_callback(_background_tasks.discard)

    async def _run_turn_bg(
        msg_body: _JsonObject,
        conv: str,
    ) -> None:
        _subagent_wake_pending.discard(conv)
        _wake_not_run_actors.pop(conv, None)
        # Capture our own task so the finally floor can identity-compare before
        # clearing the slot (see below).
        _own_task = asyncio.current_task()
        _turn_message_bodies[conv] = msg_body
        _own_epoch = _turn_bind_epoch.get(conv)

        def owns_turn() -> bool:
            """Whether this task still owns the session's turn generation."""
            return (
                _own_task is not None
                and _active_turns.get(conv) is _own_task
                and _turn_bind_epoch.get(conv) == _own_epoch
            )

        # A fresh turn is binding: whatever desync the previous turn ended on is
        # resolved now. Also clear a stale publish-once token (e.g. left set by a
        # wedged stream that never reached its own _on_proxy_stream_end) so it
        # can't suppress this turn's legitimate terminal publish.
        _desynced_sessions.discard(conv)
        _desync_terminalized.pop(conv, None)
        handed_off = [False]
        # Locate any uncoded exception logged below in the turn phase (this task's
        # context carries it for its lifetime). Coded errors keep their own phase.
        with (
            scheduled_run_scope(_turn_occurrences.get(conv), session_id=conv),
            phase_scope(ErrorPhase.TURN),
        ):
            try:
                await _run_turn_bg_setup_and_stream(msg_body, conv, handed_off)
            except _ContextWindowOverflow:
                # Re-raise so the streaming-phase handler (which publishes the
                # error event) is never shadowed by the generic except below.
                raise
            except asyncio.CancelledError as exc:
                owns_active_turn = owns_turn()
                _logger.error(
                    "turn cancelled for %s: %s",
                    conv,
                    exc,
                    exc_info=True,
                    extra=debug_event(
                        "runner_turn_cancelled",
                        session_id=conv,
                        turn_epoch=_own_epoch,
                        current_turn_epoch=_turn_bind_epoch.get(conv),
                        current_response_id=_live_response_id.get(conv),
                        runner_shutting_down=_shutting_down.is_set(),
                        interrupt_marked=conv in _interrupted_sessions,
                        desync_marked=conv in _desynced_sessions,
                        handed_to_harness=handed_off[0],
                        owns_active_turn=owns_active_turn,
                        task_cancel_count=_own_task.cancelling() if _own_task else None,
                    ),
                )
                if owns_active_turn:
                    _on_proxy_stream_end(conv, error={"message": f"turn setup failed: {exc}"})
                raise
            except Exception as exc:
                owns_active_turn = owns_turn()
                # An undeclared sub-agent is a spec problem the caller fixes,
                # already logged where it was detected; report it typed.
                unresolved_sub_agent = (
                    isinstance(exc, OmnigentError) and exc.code == ErrorCode.SUB_AGENT_UNRESOLVED
                )
                if not unresolved_sub_agent:
                    _logger.log(
                        logging.ERROR if owns_active_turn else logging.WARNING,
                        "turn setup failed for %s: %s",
                        conv,
                        exc,
                        exc_info=True,
                        extra={"session_id": conv},
                    )
                if not owns_active_turn:
                    return
                error: dict[str, object]
                if unresolved_sub_agent:
                    error = {"code": ErrorCode.SUB_AGENT_UNRESOLVED, "message": str(exc)}
                else:
                    detail = _client_safe_error_detail(exc, context="turn setup")
                    error = {"message": f"turn setup failed: {detail}"}
                    if isinstance(exc, _SubAgentMetadataUnavailableError):
                        # The turn fails, but with internal_error so callers can tell an
                        # unreadable-metadata failure (worth retrying) from a refusal.
                        error["code"] = exc.code
                if not handed_off[0]:
                    identity = _input_identity(msg_body)
                    if identity:
                        _publish_event(
                            conv,
                            _response_failed_payload(
                                {**error, "undelivered": True},
                                input_identity=identity,
                            ),
                        )
                _on_proxy_stream_end(conv, error=error)
            finally:
                # Permanent-wedge floor: guarantee _active_turns is never left stale,
                # however the body exits — including a BaseException that escapes
                # ``except Exception``. A setup-phase abnormal exit otherwise leaves
                # the slot set and every later message buffers forever.
                #
                # Identity compare-and-clear: only finalize when the slot STILL holds
                # THIS turn's own task. A turn that ended cleanly already popped its
                # slot via _on_proxy_stream_end, which schedules a continuation that
                # can bind a NEW turn's task under the same conv — a bare
                # ``conv in _active_turns`` check would then let this stale finally
                # clobber the newer turn (the same class of bug the ExecutorAdapter
                # identity CAS fixes). When the slot is a None sentinel or a
                # different task, this turn is already accounted for — skip.
                if owns_turn():
                    _on_proxy_stream_end(conv)
                if _turn_message_bodies.get(conv) is msg_body:
                    _turn_message_bodies.pop(conv, None)

    def _turn_reasoning(conv: str, msg_body: _JsonObject) -> _JsonObject | None:
        """Reasoning block to forward on a turn, or ``None`` when unset.

        An explicit per-event value wins; otherwise the session's remembered
        effort (session-init snapshot or a later ``effort_change``) applies, so
        an in-process harness sees the same effort a native TUI got on its argv.

        :param conv: Session/conversation id.
        :param msg_body: The dispatched message body.
        :returns: ``{"effort": "<level>"}`` or ``None``.
        """
        raw = msg_body.get("reasoning")
        if isinstance(raw, dict):
            effort = raw.get("effort")
            if isinstance(effort, str) and effort:
                return {"effort": effort}
        remembered = _session_reasoning_effort.get(conv)
        return {"effort": remembered} if remembered else None

    async def _run_turn_bg_setup_and_stream(
        msg_body: _JsonObject,
        conv: str,
        handed_off: list[bool],
    ) -> None:
        _dispatched_agent_id = cast(
            str | None, msg_body.get("agent_id")
        ) or _session_agent_ids.get(conv)
        await _sync_session_agent(
            conv, _dispatched_agent_id, cast(str | None, msg_body.get("agent_revision"))
        )
        _note_session_harness_override(conv, cast(str | None, msg_body.get("harness_override")))
        spec_cache_generation = _session_cache_generation(conv)

        cached_spec_entry = _gated_session_spec_entry(conv)
        cached_spec = _unwrap_resolved_spec(cached_spec_entry)
        cached_spec_workdir = _resolved_spec_workdir(cached_spec_entry)
        needs_start_gate = False
        if cached_spec is None and spec_resolver is not None:
            _aid = _dispatched_agent_id
            if _aid:
                try:
                    resolved = await spec_resolver(_aid, conv)
                    if isinstance(resolved, ResolvedSpec):
                        cached_spec = _unwrap_resolved_spec(resolved)
                        cached_spec_workdir = _resolved_spec_workdir(resolved)
                        cached_spec_entry = resolved
                        needs_start_gate = True
                    elif resolved is not None:
                        cached_spec = resolved
                        cached_spec_entry = resolved
                        needs_start_gate = True
                except (httpx.HTTPError, RuntimeError):
                    _logger.warning(
                        "Spec resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )
            else:
                try:
                    cached_spec = await _resolve_session_agent_spec(conv)
                    cached_spec_entry = _session_spec_cache.get(conv)
                    cached_spec_workdir = _resolved_spec_workdir(cached_spec_entry)
                except (OmnigentError, httpx.HTTPError, RuntimeError) as exc:
                    if (
                        isinstance(exc, OmnigentError)
                        and exc.code == ErrorCode.SUB_AGENT_UNRESOLVED
                    ):
                        raise
                    _logger.warning(
                        "On-demand agent resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )

        _sa_name = await _recover_sub_agent_name(conv)
        # The child's workdir is rooted before _spec_with_workdir_paths below,
        # which joins relative local-tool paths onto whatever workdir is current.
        if _sa_name and cached_spec is not None:
            sub_entry = _native_runtime._resolve_sub_agent_spec_entry(cached_spec_entry, _sa_name)
            if sub_entry is None:
                # A miss is expected only on the entry already selected for this
                # child (the child itself, or a mirror's owner); a fresh parent
                # tree, or one cached before the name was known, is decided now.
                if needs_start_gate or not _cached_entry_selected_for(
                    conv, cached_spec_entry, _sa_name
                ):
                    await _reject_unresolved_sub_agent(
                        conv, _sa_name, cached_spec_entry, generation=spec_cache_generation
                    )
            else:
                cached_spec_entry = sub_entry
                sub_spec = _unwrap_resolved_spec(sub_entry)
                needs_start_gate = needs_start_gate or sub_spec is not cached_spec
                cached_spec = sub_spec
                cached_spec_workdir = _resolved_spec_workdir(sub_entry)

        cached_spec = _spec_with_workdir_paths(cached_spec, cached_spec_workdir)

        harness_name: str | None = None
        raw_harness: str | None = None
        spawn_env: dict[str, str] | None = None
        instructions: str | None = None
        if cached_spec is not None:
            # The session's recorded override outranks the spec (mirrors
            # _initialize_session): the native terminal forward carries no
            # per-event harness_override, so resolving from the body alone
            # dropped a later turn back onto the spec's harness and evicted
            # the override harness mid-session.
            raw_harness = (
                _session_harness_overrides.get(conv)
                or cast(str | None, msg_body.get("harness_override"))
                or cached_spec.executor.config.get("harness")
                or cached_spec.executor.type
            )
            harness_name = canonicalize_harness(raw_harness) or raw_harness
            if needs_start_gate:
                cached_spec = await _apply_agent_start_gate(cached_spec, harness_name)
            cached_spec_entry = _rewrap_like(cached_spec_entry, cached_spec, cached_spec_workdir)
            if _session_cache_generation_is_current(conv, spec_cache_generation):
                _session_spec_cache[conv] = cached_spec_entry
                _session_spec_start_harness[conv] = (cached_spec_entry, harness_name)
                _session_spec_sub_agent[conv] = (cached_spec_entry, _sa_name or None)

        if conv not in _session_histories:
            _session_histories[conv] = (
                [] if is_native_harness(harness_name) else await _load_history_as_input(conv)
            )
        _raw_per_request_instructions = cast(str | None, msg_body.get("instructions"))
        # The turn's Genie mode, recorded so a later spawn that serves this turn carries it.
        turn_genie_mode = _turn_genie_mode(conv, msg_body)
        if cached_spec is not None:
            spawn_env = _build_spawn_env_from_spec(
                cached_spec,
                cast(str, raw_harness),
                workdir=cached_spec_workdir,
                cwd=await _session_runtime_cwd(conv),
                model_override=cast(str | None, msg_body.get("model_override")),
                session_id=conv,
                resource_registry=resource_registry,
                genie_permission_mode=turn_genie_mode,
            )
            # Gated harnesses use nullable to avoid the fallback literal.
            _authored_bg = raw_author_instructions(cached_spec) is not None
            if harness_name in GATED_COMPOSED_INSTRUCTION_HARNESSES:
                instructions = build_instructions_nullable(
                    cached_spec, _raw_per_request_instructions, []
                )
            else:
                instructions = build_instructions(
                    cached_spec,
                    _raw_per_request_instructions,
                    [],
                    framework_instructions=claude_sdk_session_instructions(harness_name, conv),
                )
            # Warn once per (conversation, harness, delivery) if the agent has
            # authored instructions but the harness can't deliver them.
            if _authored_bg and harness_name:
                _bg_caps = harness_capabilities().get(harness_name)
                _bg_delivery = (
                    _bg_caps.instruction_delivery
                    if _bg_caps is not None
                    else InstructionDelivery.UNKNOWN
                )
                _bg_warn_key = (harness_name, _bg_delivery)
                if _bg_warn_key not in _instruction_delivery_warned.get(conv, ()):
                    _instruction_delivery_warned.setdefault(conv, set()).add(_bg_warn_key)
                    if _bg_delivery in (
                        InstructionDelivery.NOT_DELIVERED,
                        InstructionDelivery.UNKNOWN,
                    ):
                        _logger.warning(
                            "agent instructions not delivered for session=%s "
                            "harness=%s delivery=%s — authored instructions "
                            "accepted but have no delivery channel on this harness.",
                            conv,
                            harness_name,
                            _bg_delivery.value,
                            extra={"session_id": conv},
                        )

        ctx = TurnDispatch(
            agent_id=_dispatched_agent_id,
            harness=harness_name,
            spawn_env=spawn_env,
            spec_entry=cached_spec_entry,
            has_mcp_servers=(
                (cached_spec is not None and bool(cached_spec.mcp_servers))
                or msg_body.get("has_mcp_servers") is True
            ),
            instructions=instructions,
        )

        harness_body: _JsonObject = {
            "type": "message",
            "role": "user",
            "model": msg_body.get("model", ""),
            FACTORY_ROLE_AUTOMATION_KEY: msg_body.get(FACTORY_ROLE_AUTOMATION_KEY) is True,
        }
        _authorized_shell = msg_body.get("authorized_native_shell_command")
        if isinstance(_authorized_shell, str):
            harness_body["authorized_native_shell_command"] = _authorized_shell
        # The routed model rides in-band on the forwarded message. This body is
        # built field by field (not copied), so it must be threaded explicitly:
        # the harness forwards it onto CreateResponseRequest.model_override and
        # the executor adapter into ExecutorConfig.model, which is how a native
        # terminal learns to switch models for this turn.
        _model_override = msg_body.get("model_override")
        if isinstance(_model_override, str) and _model_override:
            harness_body["model_override"] = _model_override
        # The web's stable id for this message: stamped on the turn's failure
        # so the server can settle exactly this queued entry, not the oldest.
        _stable_id = msg_body.get("stable_id")
        if isinstance(_stable_id, str) and _stable_id:
            harness_body["input_stable_id"] = _stable_id
            _logger.info(
                "_run_turn_bg: conv=%s received model_override=%s (forwarding to harness)",
                conv,
                _model_override,
                extra={"session_id": conv},
            )
        harness_body.update(input_attributes(msg_body))
        if msg_body.get("factory_capped_input") is True:
            harness_body["factory_capped_input"] = True
        # Resolve the effort for this turn — an explicit per-event value, else
        # the session's remembered one — then deliver only what this harness can
        # accept. The persisted effort is validated at create against the union
        # vocabulary, so a value that is legal there ("none" on an
        # Anthropic-family harness) can still be foreign here, and the executors
        # reject an unsupported value by failing the turn. The native launch path
        # filters the same way (see native/orchestration.py's ``--effort``
        # guard); an unknown harness is passed through rather than dropped, since
        # a plugin harness may accept efforts this registry has never heard of.
        _reasoning = _turn_reasoning(conv, msg_body)
        if _reasoning is not None:
            from omnigent.util.reasoning_effort import efforts_for_harness, format_supported

            _effort = _reasoning["effort"]
            _supported = efforts_for_harness(harness_name)
            if _supported is None or _effort in _supported:
                harness_body["reasoning"] = _reasoning
            else:
                _logger.warning(
                    "_run_turn_bg: conv=%s dropping reasoning effort %r — harness %s accepts %s",
                    conv,
                    _effort,
                    harness_name,
                    format_supported(_supported) if _supported else "no effort override",
                )
        if _session_histories[conv]:
            harness_body["content"] = _session_histories[conv]
        else:
            harness_body["content"] = msg_body.get(
                "content",
                [],
            )
        _content = cast(list[object], harness_body.get("content", []))
        _content_summary = []
        for _ci in _content:
            if isinstance(_ci, dict):
                _ct = _ci.get("type", "?")
                if _ct == "message":
                    _blocks = cast(list[object], _ci.get("content", []))
                    _block_types = [b.get("type") for b in _blocks if isinstance(b, dict)]
                    _content_summary.append(f"msg({_ci.get('role', '?')}, blocks={_block_types})")
                else:
                    _content_summary.append(str(_ct))
        _logger.info(
            "_run_turn_bg: conv=%s history_msgs=%d content_summary=%s",
            conv,
            len(_content),
            _content_summary[:20],
            extra={"session_id": conv},
        )

        if instructions:
            harness_body["instructions"] = instructions

        # Built-in schemas depend on this process's routing answer, which a later
        # session-init envelope can change. Rebuild only this session's built-ins
        # when the answer it was built under has moved, keeping its MCP entries and
        # hash so discovery is not repeated. Nothing shared is cleared, so another
        # session's in-flight MCP discovery is never disturbed.
        routing_now = (routing_stamp(), child_questions_stamp())
        routing_stale = (
            conv in _session_tool_schemas
            and _session_tool_schemas_routing.get(conv) != routing_now
        )
        if conv not in _session_tool_schemas or routing_stale:
            kept_mcp = (
                [t for t in _session_tool_schemas.get(conv, []) if _is_mcp_tool_schema(t)]
                if routing_stale
                else []
            )
            all_tools: list[_JsonObject] = []
            if cached_spec is not None:
                try:
                    from omnigent.tools.manager import (
                        ToolManager,
                    )

                    _tmgr = ToolManager(
                        cached_spec,
                        workdir=_resolved_workdir_for_spec(cached_spec_entry, runner_workspace),
                        os_env_schema_only=True,
                    )
                    all_tools.extend(_tmgr.get_tool_schemas())
                except (
                    ImportError,
                    ValueError,
                    RuntimeError,
                ):
                    _logger.warning(
                        "ToolManager schema build failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )
            # Stamped before the MCP await below, so a flip during discovery is seen next turn.
            _session_tool_schemas[conv] = all_tools + kept_mcp
            _session_tool_schemas_routing[conv] = routing_now

        if cached_spec and cached_spec.mcp_servers:
            from omnigent.runner.mcp_manager import compute_spec_hash

            _mcp_hash = compute_spec_hash(list(cached_spec.mcp_servers))
            if _mcp_hash != _session_mcp_spec_hash.get(conv):
                _session_mcp_proxy = ProxyMcpManager(
                    conv,
                    server_client,
                    execution_registry=mcp_execution_registry,
                    reattach_client_factory=mcp_reattach_client_factory,
                )
                try:
                    mcp_result = await _session_mcp_proxy.schemas_for(
                        cached_spec,
                    )
                    _builtin_tools = [
                        t
                        for t in _session_tool_schemas.get(conv, [])
                        if not _is_mcp_tool_schema(t)
                    ]
                    _session_tool_schemas[conv] = _builtin_tools + list(mcp_result.schemas)
                    _session_mcp_spec_hash[conv] = _mcp_hash
                except (
                    httpx.HTTPError,
                    RuntimeError,
                    ValueError,
                ):
                    _logger.warning(
                        "MCP schema resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )

        from omnigent.runner.tool_dispatch import filter_workflow_tool_schemas

        _spec_tools = filter_workflow_tool_schemas(
            _session_tool_schemas.get(conv) or [],
            enabled=await server_workflows_enabled(server_client),
        )
        from omnigent.runner.tool_dispatch import shape_turn_browser_tools

        _spec_tools = await shape_turn_browser_tools(
            _spec_tools, msg_body, server_client=server_client, agent_spec=cached_spec
        )
        _client_tools = cast(list[_JsonObject], msg_body.get("tools") or [])
        merged_tools = _merge_request_client_tools(_spec_tools, _client_tools)
        if merged_tools:
            harness_body["tools"] = merged_tools
        _spec_names = {
            name
            for t in _spec_tools
            if isinstance(t, dict) and (name := _schema_tool_name(t)) is not None
        }
        ctx.client_side_tool_names = frozenset(
            name
            for t in _client_tools
            if isinstance(t, dict)
            and (name := _schema_tool_name(t)) is not None
            and name not in _spec_names
        )

        await _ensure_native_terminal_for_turn(conv, harness_name)

        startup_envelope = _fresh_session_init_envelope(conv)
        startup_labels = startup_envelope.snapshot.labels if startup_envelope is not None else None

        if harness_name == "claude-native":
            await _ensure_comment_relay_started(
                conv,
                await_notify=False,
                session_labels=startup_labels,
            )
        elif harness_name == "codex-native":
            from omnigent.harnesses.codex_native.bridge import (
                CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
                write_mcp_bridge_config,
            )
            from omnigent.harnesses.codex_native.bridge import (
                bridge_dir_for_bridge_id as codex_bridge_dir_for_id,
            )

            codex_labels = await _session_labels_for_runner_spawn(
                server_client=server_client,
                session_id=conv,
            )
            codex_bid = codex_labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
            codex_bdir = codex_bridge_dir_for_id(codex_bid or conv)
            write_mcp_bridge_config(codex_bdir)
            await _ensure_comment_relay_started(
                conv, explicit_bridge_dir=codex_bdir, await_notify=False
            )
        elif harness_name == "antigravity-native":
            from omnigent.harnesses.antigravity_native.bridge import (
                ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
                write_mcp_bridge_config,
            )
            from omnigent.harnesses.antigravity_native.bridge import (
                bridge_dir_for_bridge_id as antigravity_bridge_dir_for_id,
            )

            antigravity_labels = await _session_labels_for_runner_spawn(
                server_client=server_client,
                session_id=conv,
            )
            antigravity_bid = antigravity_labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY)
            antigravity_bdir = antigravity_bridge_dir_for_id(antigravity_bid or conv)
            write_mcp_bridge_config(antigravity_bdir)
            await _ensure_comment_relay_started(
                conv,
                explicit_bridge_dir=antigravity_bdir,
                await_notify=False,
                session_labels=antigravity_labels,
            )
        elif harness_name == "hermes":
            from omnigent.harnesses.hermes_native.bridge import (
                bridge_dir_for_session_id as hermes_bridge_dir_for_session,
            )

            await _ensure_comment_relay_started(
                conv,
                explicit_bridge_dir=hermes_bridge_dir_for_session(conv),
                await_notify=False,
            )
        elif binding := _session_comment_relays.get(conv):
            await _ensure_comment_relay_started(
                conv, explicit_bridge_dir=binding.bridge_dir, await_notify=False
            )

        try:
            response = await _stream_message_to_harness(
                harness_body,
                conv,
                dispatch=ctx,
            )
        finally:
            _session_init_envelopes.pop(conv, None)
        if isinstance(response, StreamingResponse):
            handed_off[0] = True
            await _drain_streaming_response(response, conv)
        else:
            error = _harness_error_response_error(response)
            _logger.error(
                "turn bg error for %s: %s",
                conv,
                error["message"],
                extra={"session_id": conv},
            )
            identity = _input_identity(harness_body)
            if identity:
                _publish_event(
                    conv,
                    _response_failed_payload(
                        {**error, "undelivered": True},
                        source="harness",
                        input_identity=identity,
                    ),
                )
            _on_proxy_stream_end(conv, error=error)

    async def _drain_streaming_response(
        response: StreamingResponse,
        session_id: str,
    ) -> None:
        try:
            async for _chunk in response.body_iterator:
                pass
        except asyncio.CancelledError:
            # Identity guard (same generation-ownership class as
            # _on_proxy_stream_end and the _run_turn_bg finally floor): the drain
            # runs INLINE in this turn's own _run_turn_bg task, so the slot should
            # still hold that task. Only clear when it does — if a newer turn has
            # taken the slot, this is a stale finalizer and must not pop the newer
            # turn's state, response id, or publish a spurious idle over it.
            # ``delete_session`` pops the slot before cancelling, so an empty
            # slot still means "no newer turn took over" — publish for it too.
            _slot = _active_turns.get(session_id)
            if _slot is None or _slot is asyncio.current_task():
                _active_turns.pop(session_id, None)
                _release_taken_turn(session_id)
                # Clear the live response AND the in-flight marker together (B1
                # class fix): a bare pop would leak the process-manager marker and
                # the idle reaper would skip the harness forever.
                _release_live_turn_markers(session_id)
                # Publish-once guard, epoch-scoped (same token as
                # _on_proxy_stream_end): suppress this ``idle`` only if recovery
                # claimed the terminal for THIS generation's epoch.
                if _desync_terminalized.get(session_id) == _turn_bind_epoch.get(session_id, 0):
                    _desync_terminalized.pop(session_id, None)
                else:
                    _publish_turn_status(session_id, "idle")
            raise
        except (httpx.HTTPError, RuntimeError, StopAsyncIteration) as exc:
            _logger.error(
                "drain failed for %s: %s",
                session_id,
                exc,
                exc_info=True,
            )
            _on_proxy_stream_end(
                session_id,
                error={
                    "message": f"background turn drain failed: {exc}",
                },
            )

    async def _stream_message_to_harness(
        body: _JsonObject,
        conv_id: str,
        dispatch: TurnDispatch | None = None,
    ) -> Response:
        # An older server's turn cannot reuse a previous server's delegation.
        _turn_automation_delegation[conv_id] = body.get(FACTORY_ROLE_AUTOMATION_KEY) is True
        stream_turn_epoch = _turn_bind_epoch.get(conv_id, 0)

        async def failed_spec_stream(error_type: str, message: str) -> AsyncIterator[bytes]:
            if _turn_bind_epoch.get(conv_id, 0) != stream_turn_epoch:
                return
            error = {"message": message, "type": error_type, "undelivered": True}
            identity = _input_identity(body)
            _publish_event(conv_id, _response_failed_payload(error, input_identity=identity))
            _on_proxy_stream_end(conv_id, error=error)
            yield _response_failed_event(error, input_identity=identity)

        manager = cast(HarnessProcessManager, process_manager)
        harness_name = dispatch.harness if dispatch else cast(str | None, body.get("harness"))
        spawn_env = dispatch.spawn_env if dispatch else None
        legacy_model_env: dict[str, str] = {}
        if dispatch is None and body.get("spawn_env") is not None:
            try:
                compatible_env = _compatible_stream_spawn_env(
                    harness_name or "", body["spawn_env"]
                )
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": (
                            "spawn_env must be an object. A model override must be a string "
                            "without NUL characters."
                        ),
                    },
                )
            if compatible_env and body.get("model_override") is None:
                legacy_model_env = compatible_env
                body = {**body, "model_override": next(iter(compatible_env.values()))}
        selected_spec_entry = dispatch.spec_entry if dispatch else None
        _note_session_harness_override(conv_id, cast(str | None, body.get("harness_override")))
        # Shared agent-change invalidation for both dispatch paths.
        _ds_agent_id = (
            dispatch.agent_id
            if dispatch
            else cast(str | None, body.get("agent_id")) or _session_agent_ids.get(conv_id)
        )
        await _sync_session_agent(
            conv_id,
            _ds_agent_id,
            None if dispatch else cast(str | None, body.get("agent_revision")),
        )
        startup_envelope = _fresh_session_init_envelope(conv_id)
        startup_labels = startup_envelope.snapshot.labels if startup_envelope is not None else None
        if not harness_name or (dispatch is None and spec_resolver is not None):
            from omnigent.runner.policy import AgentStartPolicyError

            _agent_id = _ds_agent_id
            spec_cache_generation = _session_cache_generation(conv_id)
            _sub_agent_name = await _recover_sub_agent_name(conv_id)
            try:
                launch = await _resolve_harness_launch(
                    resource_registry=resource_registry,
                    agent_id=_agent_id,
                    spec_resolver=spec_resolver,
                    session_id=conv_id,
                    model_override=cast(str | None, body.get("model_override")),
                    # Explicit stream selection wins; otherwise retain the
                    # session override when the turn body omits it.
                    harness_override=(
                        harness_name
                        or _session_harness_overrides.get(conv_id)
                        or cast(str | None, body.get("harness_override"))
                    ),
                    sub_agent_name=_sub_agent_name,
                    cwd=await _session_runtime_cwd(conv_id),
                    effective_spec_entry=_gated_session_spec_entry(conv_id, harness_name),
                    on_unresolved_sub_agent=functools.partial(
                        _reject_unresolved_sub_agent, generation=spec_cache_generation
                    ),
                    genie_permission_mode=_turn_genie_mode(conv_id, body),
                )
                harness_name, spawn_env = launch.harness, launch.spawn_env
                selected_spec_entry = launch.spec_entry
                if selected_spec_entry is not None and _session_cache_generation_is_current(
                    conv_id, spec_cache_generation
                ):
                    _session_spec_cache[conv_id] = selected_spec_entry
                    _session_spec_start_harness[conv_id] = (selected_spec_entry, harness_name)
                    _session_spec_sub_agent[conv_id] = (
                        selected_spec_entry,
                        _sub_agent_name or None,
                    )
            except AgentStartPolicyError as exc:
                return _agent_start_policy_failure(exc)
            except SessionAgentMissingError:
                return JSONResponse(
                    status_code=410,
                    content={
                        "error": ErrorCode.SESSION_AGENT_MISSING,
                        "detail": SESSION_AGENT_MISSING_MESSAGE,
                    },
                )
            except _CopyOnWriteSetupError as exc:
                return _copy_on_write_setup_failure(conv_id, exc)
            except (ValueError, OmnigentError) as exc:
                if isinstance(exc, OmnigentError) and exc.code == ErrorCode.SUB_AGENT_UNRESOLVED:
                    return JSONResponse(
                        status_code=exc.http_status,
                        content={"error": exc.code, "detail": exc.message},
                    )
                detail = _client_safe_error_detail(exc, context="harness config")
                return JSONResponse(
                    status_code=exc.http_status if isinstance(exc, OmnigentError) else 400,
                    content={
                        "error": {
                            "code": exc.code
                            if isinstance(exc, OmnigentError)
                            else "invalid_input",
                            "message": detail,
                        },
                        "detail": detail,
                    },
                )
            except (httpx.HTTPError, RuntimeError) as exc:
                if not harness_name:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "spec_resolver_failed",
                            "detail": _spec_resolve_error_detail(exc),
                        },
                    )
                _logger.warning(
                    "turn spec resolution failed before harness acquisition for %s",
                    conv_id,
                    exc_info=True,
                    extra={
                        "session_id": conv_id,
                        "event_name": "runner_turn_spec_resolution_failed",
                    },
                )
                return StreamingResponse(
                    failed_spec_stream(
                        type(exc).__name__, "Failed to resolve the agent spec for this turn."
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        from omnigent.sandbox.copy_on_write import (
            SHARED_ENVIRONMENT_VAR,
            export_shared_environment,
            has_copy_on_write,
            validate_copy_on_write_harness,
        )

        stream_spec_entry = selected_spec_entry
        if stream_spec_entry is None:
            stream_spec_entry = _session_spec_cache.get(conv_id) or _session_root_spec_cache.get(
                conv_id
            )
        stream_spec = _unwrap_resolved_spec(stream_spec_entry)
        if stream_spec is None and _ds_agent_id and spec_resolver is not None:
            generation = _session_cache_generation(conv_id)
            try:
                resolved = await spec_resolver(_ds_agent_id, conv_id)
            except (OmnigentError, httpx.HTTPError, RuntimeError):
                resolved = None
            stream_spec = _unwrap_resolved_spec(resolved)
            # Keep the extraction for later turns; each resolution holds a bundle directory.
            if resolved is not None and _session_cache_generation_is_current(conv_id, generation):
                _session_root_spec_cache[conv_id] = resolved
        if has_copy_on_write(
            getattr(stream_spec, "os_env", None)
        ) or resource_registry.uses_copy_on_write(conv_id):
            if stream_spec is None:
                return JSONResponse(
                    status_code=503, content={"error": "copy_on_write session spec unavailable"}
                )
            try:
                validate_copy_on_write_harness(stream_spec.os_env, harness_name)
                environment = resource_registry.resolve_environment(
                    conv_id, DEFAULT_ENVIRONMENT_ID, stream_spec
                )
                policy = getattr(environment, "sandbox", None)
                if policy is None:
                    raise ValueError("copy_on_write requires a local sandbox environment")
                environment.prepare_sandbox(policy)
                spawn_env = dict(spawn_env or {})
                spawn_env[SHARED_ENVIRONMENT_VAR] = export_shared_environment(policy)
            except ValueError as exc:
                return _copy_on_write_setup_failure(conv_id, exc)

        if spawn_env is None:
            spawn_env = await _resolve_native_spawn_env(
                harness_name,
                conv_id,
                server_client=server_client,
                optional_labels=startup_labels,
            )

        if legacy_model_env and spec_resolver is None:
            spawn_env = {**(spawn_env or {}), **legacy_model_env}

        agent_version = (
            dispatch.agent_version if dispatch else cast(int | None, body.get("agent_version"))
        )
        if agent_version is not None and conv_id in _version_cache:
            if agent_version > _version_cache[conv_id]:
                await manager.release(conv_id)
        if agent_version is not None:
            _version_cache[conv_id] = agent_version

        if dispatch is None and framework_context_ids(body.get("content")):
            # Receipt-bearing native forwards need the background path's recovery.
            await _ensure_native_terminal_for_turn(conv_id, harness_name)

        if harness_name == "opencode-native":
            # Turn-path cold-boot: ensure the terminal exists before the turn.
            # A launch failure here aborts the turn with a 503 (reraise=True),
            # unlike the create-session arms that publish a start-error event.
            try:
                await _launch_native_terminal(
                    harness_name,
                    NativeLaunchContext(
                        session_id=conv_id,
                        agent_spec=selected_spec_entry,
                        resource_registry=resource_registry,
                        publish_event=_publish_event,
                        server_client=server_client,
                        ensure_comment_relay=functools.partial(
                            _ensure_comment_relay_started,
                            effective_spec_entry=selected_spec_entry,
                        ),
                    ),
                    ensure_locks=_opencode_terminal_ensure_locks,
                    resolve_agent_spec=(
                        None
                        if selected_spec_entry is not None
                        else lambda: _resolve_session_agent_spec_or_none(conv_id)
                    ),
                    reraise=True,
                )
            except Exception as exc:
                _logger.exception(
                    "opencode-native cold-boot ensure failed for %s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "opencode_native_boot_failed",
                        "detail": _client_safe_error_detail(exc, context="opencode-native boot"),
                    },
                )

        # A required-terminal exit recorded before this turn belongs to an
        # earlier stream; only exits observed from here on can end this one.
        _required_terminal_exit_errors.pop(conv_id, None)
        _clean_terminal_exit_responses.pop(conv_id, None)
        try:
            client = await manager.get_client(conv_id, harness_name, env=spawn_env)
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "harness_spawn_failed",
                    "detail": _client_safe_error_detail(exc, context="harness spawn"),
                },
            )

        _turn_agent_id = dispatch.agent_id if dispatch else cast(str | None, body.get("agent_id"))
        _has_mcp_hint = dispatch.has_mcp_servers if dispatch else body.get("has_mcp_servers")
        _turn_spec: object | None = _unwrap_resolved_spec(selected_spec_entry)
        _turn_spec_entry: object | None = selected_spec_entry
        _turn_spec_resolved = selected_spec_entry is not None
        _mcp_schemas: list[_JsonObject] = []
        _mcp_tool_names: set[str] = set()
        _eager_spec_error: tuple[str, str] | None = None
        if _has_mcp_hint is True and _turn_agent_id:
            if _turn_spec_entry is None:
                _turn_spec_entry = _session_spec_cache.get(
                    conv_id
                ) or _session_root_spec_cache.get(conv_id)
            _turn_spec = _unwrap_resolved_spec(_turn_spec_entry)
            if _turn_spec is None and spec_resolver is not None:
                generation = _session_cache_generation(conv_id)
                try:
                    _resolved_turn_spec = await spec_resolver(_turn_agent_id, conv_id)
                    _turn_spec = _unwrap_resolved_spec(_resolved_turn_spec)
                except (httpx.HTTPError, RuntimeError) as exc:
                    _logger.warning(
                        "eager turn spec resolution failed for %s: %s",
                        conv_id,
                        exc,
                        exc_info=True,
                        extra={
                            "session_id": conv_id,
                            "event_name": "runner_turn_spec_resolution_failed",
                            "attributes": {"phase": "eager", "exception_type": type(exc).__name__},
                        },
                    )
                    _eager_spec_error = (
                        type(exc).__name__,
                        "Failed to resolve the agent spec for this turn.",
                    )
                else:
                    if _resolved_turn_spec is not None and _turn_spec is not None:
                        if _session_cache_generation_is_current(conv_id, generation):
                            _session_root_spec_cache[conv_id] = _resolved_turn_spec
                        _turn_spec_entry = _resolved_turn_spec
            _turn_spec_resolved = True
            _turn_mcp = ProxyMcpManager(
                conv_id,
                server_client,
                execution_registry=mcp_execution_registry,
                reattach_client_factory=mcp_reattach_client_factory,
            )
            if _eager_spec_error is None and _turn_spec is not None:
                try:
                    _mcp = await _turn_mcp.schemas_for(cast(AgentSpec, _turn_spec))
                    _mcp_schemas = _mcp.schemas
                    _mcp_tool_names = _mcp.tool_names
                    for _srv, _err in _mcp.failures.items():
                        _logger.warning(
                            "runner MCP %r unavailable for this turn: %s",
                            _srv,
                            _err,
                            extra={"session_id": conv_id},
                        )
                except Exception:
                    _logger.exception(
                        "runner mcp_manager.schemas_for failed", extra={"session_id": conv_id}
                    )

        async def _resolve_turn_spec_lazy() -> tuple[object | None, tuple[str, str] | None]:
            nonlocal _turn_spec, _turn_spec_entry, _turn_spec_resolved
            if _turn_spec_resolved:
                return _turn_spec_entry or _turn_spec, None
            _turn_spec_resolved = True
            session_cached = _session_spec_cache.get(conv_id)
            if session_cached is not None:
                _turn_spec_entry = session_cached
                _turn_spec = _unwrap_resolved_spec(session_cached)
                return session_cached, None
            if not _turn_agent_id or spec_resolver is None:
                return None, None
            cached = _session_root_spec_cache.get(conv_id)
            if cached is not None:
                _turn_spec_entry = cached
                _turn_spec = _unwrap_resolved_spec(cached)
                return cached, None
            generation = _session_cache_generation(conv_id)
            try:
                resolved = await spec_resolver(_turn_agent_id, conv_id)
            except (httpx.HTTPError, RuntimeError) as exc:
                _logger.warning(
                    "lazy turn spec resolution failed for %s: %s",
                    conv_id,
                    exc,
                    exc_info=True,
                    extra={
                        "session_id": conv_id,
                        "event_name": "runner_turn_spec_resolution_failed",
                        "attributes": {"phase": "lazy", "exception_type": type(exc).__name__},
                    },
                )
                return None, (
                    type(exc).__name__,
                    "Failed to resolve the agent spec for this turn.",
                )
            if resolved is not None:
                if _session_cache_generation_is_current(conv_id, generation):
                    _session_root_spec_cache[conv_id] = resolved
                _turn_spec_entry = resolved
                _turn_spec = _unwrap_resolved_spec(resolved)
                return resolved, None
            return None, None

        async def proxy_stream() -> AsyncIterator[bytes]:
            import asyncio as _asyncio
            import json as _json

            from omnigent.runner.tool_dispatch import (
                dispatch_tool_locally,
                get_arguments,
                get_call_id,
                get_item_id,
                get_tool_name,
                is_action_required,
                should_dispatch_locally,
            )

            turn_input_identity = _input_identity(body)
            if (
                harness_name == "claude-native"
                and body.get("factory_capped_input") is True
                and isinstance(capped_input_id := turn_input_identity.get("input_stable_id"), str)
            ):
                native_input_completions.expect_claude(conv_id, capped_input_id)
                from omnigent.native.input_completion import ARMED_MARKER

                marker = (await _claude_prompt_bridge_dir(conv_id)) / ARMED_MARKER
                await asyncio.to_thread(marker.touch)
                native_completion_markers[conv_id] = marker
                _arm_native_completion(conv_id)
            _response_id: str | None = None
            _native_acceptance: NativeTurnAcceptance | None = None
            _sdk_turn_elicitations: set[str] = set()

            def _owns_live_turn() -> bool:
                return _turn_bind_epoch.get(conv_id, 0) == stream_turn_epoch and (
                    _response_id is None or _live_response_id.get(conv_id) == _response_id
                )

            if not _owns_live_turn():
                return

            if _eager_spec_error is not None:
                async for failure in failed_spec_stream(*_eager_spec_error):
                    yield failure
                return

            # Compose instructions for direct-stream turns (dispatch is None;
            # background path pre-composes).
            _instr_body = body
            if dispatch is None:
                with contextlib.suppress(OmnigentError, httpx.HTTPError, RuntimeError, ValueError):
                    _instr_entry_ds = (
                        selected_spec_entry
                        if selected_spec_entry is not None
                        else await _resolve_session_spec_entry(conv_id)
                    )
                    _instr_spec_ds = _unwrap_resolved_spec(_instr_entry_ds)
                    if _instr_spec_ds is not None:
                        _per_req_instr = cast(str | None, body.get("instructions"))
                        _authored_ds = raw_author_instructions(_instr_spec_ds) is not None
                        _ic_ds = InstructionComposition(
                            authored_present=_authored_ds,
                            composed=build_instructions_nullable(
                                _instr_spec_ds, _per_req_instr, []
                            ),
                        )
                        # Gated harnesses get nullable — skip the fallback literal.
                        if harness_name in GATED_COMPOSED_INSTRUCTION_HARNESSES:
                            _instr_val = _ic_ds.composed
                            if _instr_val is not None:
                                _instr_body = {**body, "instructions": _instr_val}
                        elif _ic_ds.composed is not None:
                            _instr_body = {
                                **body,
                                "instructions": build_instructions(
                                    _instr_spec_ds,
                                    _per_req_instr,
                                    [],
                                    framework_instructions=claude_sdk_session_instructions(
                                        harness_name, conv_id
                                    ),
                                ),
                            }
                        if _authored_ds and harness_name:
                            _ds_caps = harness_capabilities().get(harness_name)
                            _ds_delivery = (
                                _ds_caps.instruction_delivery
                                if _ds_caps is not None
                                else InstructionDelivery.UNKNOWN
                            )
                            _ds_warn_key = (harness_name, _ds_delivery)
                            _already_warned_ds = _ds_warn_key in _instruction_delivery_warned.get(
                                conv_id, ()
                            )
                            if not _already_warned_ds:
                                _instruction_delivery_warned.setdefault(conv_id, set()).add(
                                    _ds_warn_key
                                )
                                if _ds_delivery in (
                                    InstructionDelivery.NOT_DELIVERED,
                                    InstructionDelivery.UNKNOWN,
                                ):
                                    _logger.warning(
                                        "agent instructions not delivered for session=%s "
                                        "harness=%s delivery=%s — authored instructions "
                                        "accepted but have no delivery channel on this harness.",
                                        conv_id,
                                        harness_name,
                                        _ds_delivery.value,
                                        extra={"session_id": conv_id},
                                    )
            if not _owns_live_turn():
                return
            event_body, restart_notice = await host_restart_notices.apply(
                conv_id, harness_name, _wrap_as_message_event(_instr_body)
            )
            if not _owns_live_turn():
                return
            instructions_update = None
            given_instructions = None
            if harness_name == "claude-native" and body.get("role", "user") == "user":
                given_instructions = latest_session_update_instructions(conv_id)
                instructions_update = session_instructions_update(conv_id)
                if instructions_update and not (
                    publication := claim_instructions_publication(conv_id)
                ):
                    instructions_update = None
                if instructions_update:
                    from omnigent.harnesses.claude_native.bridge import (
                        BRIDGE_DIR_ENV_VAR,
                        bridge_dir_for_bridge_id,
                    )

                    bridge_dir = Path(
                        (spawn_env or {}).get(BRIDGE_DIR_ENV_VAR)
                        or bridge_dir_for_bridge_id(conv_id)
                    )
                    # Unresolved until the write returns, so a cancelled or failed write retries.
                    mark_delivery_unresolved(conv_id)
                    try:
                        # Joined, so a cancelled turn keeps its slot until the write lands.
                        await to_thread_joined(
                            deliver_in_claim_order,
                            bridge_dir,
                            given_instructions,
                            publication=publication,
                        )
                    except asyncio.CancelledError:
                        # Nothing reached the harness, so no finalizer will settle this turn.
                        if _owns_live_turn():
                            _on_proxy_stream_end(
                                conv_id, owner_response_id=_response_id, cancelled=True
                            )
                        raise
                    except OSError:
                        _logger.warning(
                            "Could not deliver changed project instructions for session=%s",
                            conv_id,
                            exc_info=True,
                            extra={"session_id": conv_id},
                        )
                        instructions_update = None
                    else:
                        remember_pending_instructions(conv_id, given_instructions)
            if not _owns_live_turn():
                return
            _inject_mcp_schemas(event_body, _mcp_schemas)
            _response_data: _JsonObject = {}
            _terminal_response_type: str | None = None
            _dispatch_tasks: list[_asyncio.Task[object]] = []
            _stream_failed_error: _JsonObject | None = None
            # A sign-in refusal kept from the chat while its message waits to be resent.
            _held_refusal: _JsonObject | None = None
            _held_body: _JsonObject | None = None

            def _report_held_refusal() -> None:
                """Publish a kept sign-in refusal as the harness sent it: nothing is held."""
                nonlocal _held_refusal
                if _held_refusal is None:
                    return
                if turn_input_identity:
                    _held_refusal.update(turn_input_identity)
                _publish_event(conv_id, _held_refusal)
                _held_refusal = None

            async def _finish_harness_stream() -> _JsonObject | None:
                """Settle the owned outcome after stream close and pending dispatches."""
                nonlocal _held_refusal
                if _dispatch_tasks:
                    await _asyncio.gather(*_dispatch_tasks, return_exceptions=True)
                if not _owns_live_turn():
                    _report_held_refusal()
                    return None
                lifecycle_event: _JsonObject | None = None
                lifecycle_error: _JsonObject | None = None
                cancelled = _terminal_response_type == "response.cancelled"
                if _owns_live_turn():
                    if (
                        conv_id in _clean_terminal_exit_responses
                        and _clean_terminal_exit_responses[conv_id] == _response_id
                    ):
                        _clean_terminal_exit_responses.pop(conv_id)
                        cancelled = True
                        if _response_id is not None:
                            lifecycle_event = {
                                "type": "response.cancelled",
                                "response": {
                                    **_response_data,
                                    "status": "cancelled",
                                    "completed_at": int(time.time()),
                                },
                                **turn_input_identity,
                            }
                    elif (
                        exit_error := _required_terminal_exit_errors.pop(conv_id, None)
                    ) is not None:
                        cancelled = False
                        lifecycle_error = {**exit_error, "type": exit_error["code"]}
                        lifecycle_event = _response_failed_payload(
                            lifecycle_error, source="harness", input_identity=turn_input_identity
                        )
                if (
                    not _owns_live_turn()
                    or _turn_message_bodies.get(conv_id) is not _held_body
                    or lifecycle_event is not None
                    or cancelled
                ):
                    _report_held_refusal()
                holding = _held_refusal is not None and _stream_failed_error is not None
                if holding:
                    _hold_message_for_sign_in(conv_id, _stream_failed_error)
                    _held_refusal = None
                if lifecycle_event is not None:
                    _publish_event(conv_id, lifecycle_event)
                if (
                    instructions_update
                    and _terminal_response_type == "response.completed"
                    and not cancelled
                    and lifecycle_error is None
                    and _stream_failed_error is None
                ):
                    remember_given_instructions(conv_id, given_instructions)
                _on_proxy_stream_end(
                    conv_id,
                    error=lifecycle_error
                    or (None if holding or cancelled else _stream_failed_error),
                    owner_response_id=_response_id,
                    sign_in_hold=holding,
                    cancelled=cancelled,
                    native_acceptance=_native_acceptance,
                    acceptance_request=acceptance_request,
                )
                return lifecycle_event

            if (
                _session_harness_name(conv_id) == "antigravity-native"
                and conv_id in _interrupted_sessions
            ):
                # A Stop the runner took before agy got the message keeps it from being typed.
                if _owns_live_turn():
                    _on_proxy_stream_end(conv_id, cancelled=True)
                return
            acceptance_request = (
                _subagent_work.begin_subagent_child_acceptance(conv_id)
                if _session_harness_name(conv_id) == _CODEX_NATIVE_HARNESS
                else None
            )
            if (handoff := _turn_handoff_state.get(conv_id)) is not None and handoff[
                0
            ] == stream_turn_epoch:
                _turn_handoff_state[conv_id] = (stream_turn_epoch, True)
            try:
                # Omit headers when unset so clients without that keyword keep working.
                role_headers: dict[str, Any] = (
                    {"headers": {FACTORY_ROLE_AUTOMATION_HEADER: "true"}}
                    if _factory_role_automation(conv_id)
                    else {}
                )
                async with client.stream(
                    "POST",
                    f"/v1/sessions/{conv_id}/events",
                    json=event_body,
                    timeout=None,
                    **role_headers,
                ) as harness_resp:
                    if (handoff := _turn_handoff_state.get(conv_id)) is not None and handoff[
                        0
                    ] == stream_turn_epoch:
                        _turn_handoff_state.pop(conv_id, None)
                    if harness_resp.status_code != 200:
                        if not _owns_live_turn():
                            return
                        _logger.error(
                            "harness rejected turn delivery for %s with status %d",
                            conv_id,
                            harness_resp.status_code,
                            extra={
                                "session_id": conv_id,
                                "event_name": "harness_turn_rejected",
                                "attributes": {
                                    "harness": harness_name,
                                    "http_status": harness_resp.status_code,
                                },
                            },
                        )
                        _rejection = {
                            "status": harness_resp.status_code,
                            "undelivered": True,
                        }
                        _fail_status = _response_failed_payload(
                            _rejection,
                            source="harness",
                            input_identity=turn_input_identity,
                        )
                        _publish_event(
                            conv_id,
                            _fail_status,
                        )
                        _on_proxy_stream_end(
                            conv_id,
                            error=_rejection,
                        )
                        yield _response_failed_event(
                            _rejection,
                            source="harness",
                            input_identity=turn_input_identity,
                        )
                        return

                    _omnigent_task_id = cast(str | None, body.get("task_id"))
                    _buffer = ""
                    # Sub-agent start edge → minted child id, so the completion
                    # edge can address the child it created. Per-stream.
                    _subagent_child_futures: dict[str, _asyncio.Future[str]] = {}
                    # Sub-agent start edge → its title, so the completion edge can
                    # author the summary message (assistant messages need one).
                    _subagent_titles: dict[str, str] = {}
                    # Sub-agent child_key → its latest transcript-post task, so the
                    # mint / tool-call / completion posts for one child land in
                    # order instead of racing.
                    _subagent_post_chains: dict[str, _asyncio.Task[object]] = {}
                    _text_acc: list[str] = []
                    # Parts of _text_acc the server stored before the last completed tool
                    # call, so a later compaction snapshot already covers them.
                    _text_acc_before_tool = 0
                    async for chunk in harness_resp.aiter_text():
                        _buffer += chunk
                        while "\n\n" in _buffer:
                            frame, _, _buffer = _buffer.partition("\n\n")
                            raw_sse_bytes = (frame + "\n\n").encode("utf-8")

                            frame_lines = frame.split("\n")
                            data_index = next(
                                (
                                    i
                                    for i, line in enumerate(frame_lines)
                                    if line.startswith("data:")
                                ),
                                None,
                            )
                            data_line = frame_lines[data_index] if data_index is not None else None
                            if data_line is not None:
                                try:
                                    event = _json.loads(data_line[5:].strip())
                                except _json.JSONDecodeError:
                                    event = None
                            else:
                                event = None

                            if not _owns_live_turn():
                                _report_held_refusal()
                                # Preserve a refused input without settling the successor's turn.
                                if (
                                    isinstance(event, dict)
                                    and event.get("type") == "response.failed"
                                ):
                                    response = event.get("response")
                                    error = event.get("error") or (
                                        response.get("error")
                                        if isinstance(response, dict)
                                        else None
                                    )
                                    if (
                                        harness_name == "claude-native"
                                        and isinstance(error, dict)
                                        and error.get("code") == "databricks_sign_in_pending"
                                        and error.get("undelivered") is True
                                        and (
                                            "input_stable_id" in turn_input_identity
                                            or {"pending_id", "delivery_attempt_id"}
                                            <= turn_input_identity.keys()
                                        )
                                    ):
                                        event.update(turn_input_identity)
                                        _publish_event(conv_id, event)
                                        yield _encode_sse_event(event)
                                continue

                            _defer_publish = False
                            if event is not None:
                                has_native_acceptance = "native_acceptance" in event
                                raw_native_acceptance = event.pop("native_acceptance", None)
                                if has_native_acceptance and data_index is not None:
                                    frame_lines[data_index] = f"data: {_json.dumps(event)}"
                                    raw_sse_bytes = ("\n".join(frame_lines) + "\n\n").encode()
                                if event.get("type") == "response.created":
                                    resp_obj = event.get("response") or {}
                                    _response_data = dict(resp_obj)
                                    _response_id = resp_obj.get("id")
                                    _native_acceptance = None
                                    _terminal_response_type = None
                                    if _response_id and conv_id:
                                        _resp_to_conv[_response_id] = conv_id
                                        _live_response_id[conv_id] = _response_id
                                        turn_context = McpTurnContext.from_input(
                                            _response_id, turn_input_identity
                                        )
                                        if turn_context is None:
                                            _live_mcp_turns.pop(conv_id, None)
                                        else:
                                            _live_mcp_turns[conv_id] = turn_context
                                        manager.mark_in_flight(conv_id, _response_id)

                                _overflow = _is_context_overflow_error(event)
                                if _overflow is not None:
                                    _max_tokens, _actual_tokens, _ov_detail = _overflow
                                    raise _ContextWindowOverflow(
                                        _max_tokens,
                                        _actual_tokens,
                                        detail_message=_ov_detail,
                                    )

                                _evt_type = event.get("type")
                                if _evt_type in {
                                    "response.completed",
                                    "response.failed",
                                    "response.cancelled",
                                }:
                                    _native_acceptance = None
                                    terminal_response = event.get("response")
                                    _terminal_response_type = (
                                        _evt_type
                                        if isinstance(_response_id, str)
                                        and _response_id
                                        and isinstance(terminal_response, dict)
                                        and terminal_response.get("id") == _response_id
                                        and terminal_response.get("status")
                                        == _evt_type.split(".")[1]
                                        else None
                                    )
                                    if _terminal_response_type == "response.completed":
                                        try:
                                            _native_acceptance = TypeAdapter(
                                                NativeTurnAcceptance
                                            ).validate_python(raw_native_acceptance)
                                        except ValidationError:
                                            _native_acceptance = None
                                        if (
                                            harness_name == "codex-native"
                                            and body.get("factory_capped_input") is True
                                            and _native_acceptance is not None
                                            and isinstance(
                                                capped_input_id := turn_input_identity.get(
                                                    "input_stable_id"
                                                ),
                                                str,
                                            )
                                        ):
                                            native_input_completions.accept_codex(
                                                conv_id, _native_acceptance, capped_input_id
                                            )
                                            _arm_native_completion(conv_id)
                                if (
                                    _evt_type == "response.compaction.in_progress"
                                    and conv_id in _sdk_compact_inprogress
                                ):
                                    # _handle_claude_sdk_compact already published an
                                    # up-front spinner; drop the executor's own duplicate
                                    # so the web renders a single compaction spinner.
                                    continue
                                if _evt_type == "injection.consumed":
                                    _inj_id = event.get("injection_id")
                                    _buf = _session_message_buffers.get(conv_id)
                                    if _inj_id is not None and _buf:
                                        _consumed = [
                                            _m for _m in _buf if _m.get("injection_id") == _inj_id
                                        ]
                                        _remaining = [
                                            _m for _m in _buf if _m.get("injection_id") != _inj_id
                                        ]
                                        _session_message_buffers[conv_id] = _remaining
                                        for _m in _consumed:
                                            _remember_taken_input(conv_id, _m, active=True)
                                            _pending_id = _m.get("pending_id")
                                            if isinstance(_pending_id, str):
                                                _turn_pending_ids.setdefault(
                                                    conv_id, _TakenInputIds()
                                                )[_pending_id] = _taken_input(_m)
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "message",
                                                    "role": _m.get("role", "user"),
                                                    "content": _m.get("content", []),
                                                }
                                            )
                                    if event.get("delivery_unconfirmed") is True:
                                        _start_unconfirmed_steer_notice(conv_id)
                                    continue
                                if restart_notice is not None:
                                    await host_restart_notices.observe(
                                        conv_id, harness_name, event, carried_notice=restart_notice
                                    )
                                if _evt_type == "response.output_text.delta":
                                    delta = event.get("delta")
                                    if delta is not None:
                                        _text_acc.append(delta)
                                elif _evt_type == "response.completed":
                                    _stream_failed_error = None
                                    if _text_acc:
                                        _session_histories.setdefault(conv_id, []).append(
                                            {
                                                "type": "message",
                                                "role": "assistant",
                                                "content": [
                                                    {
                                                        "type": "output_text",
                                                        "text": "".join(_text_acc),
                                                    }
                                                ],
                                            }
                                        )
                                        _text_acc.clear()
                                    _text_acc_before_tool = 0
                                elif (
                                    _evt_type == "response.cancelled"
                                    and _terminal_response_type == _evt_type
                                ):
                                    _stream_failed_error = None
                                elif _evt_type == "response.failed":
                                    _err = event.get("error") or (event.get("response") or {}).get(
                                        "error"
                                    )
                                    _stream_failed_error = (
                                        _err
                                        if isinstance(_err, dict)
                                        else {"message": "harness turn failed"}
                                    )
                                    if (
                                        _terminal_response_type == "response.failed"
                                        and _owns_live_turn()
                                    ):
                                        # The turn's own error supersedes an earlier exit stand-in.
                                        _required_terminal_exit_errors.pop(conv_id, None)
                                    if (
                                        dispatch is not None
                                        and _owns_live_turn()
                                        and _holds_for_sign_in(conv_id, _stream_failed_error)
                                    ):
                                        # Neither fail the turn nor mark the message
                                        # undelivered: it is sent after the sign-in.
                                        _held_refusal = event
                                        _held_body = _turn_message_bodies.get(conv_id)
                                        continue
                                elif _evt_type == "response.output_item.done":
                                    _item = event.get("item")
                                    if isinstance(_item, dict):
                                        _it = _item.get("type")
                                        if _it == "function_call":
                                            if _item.get("status") == "completed":
                                                _text_acc_before_tool = len(_text_acc)
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "function_call",
                                                    "call_id": _item["call_id"],
                                                    "name": _item["name"],
                                                    "arguments": _item["arguments"],
                                                }
                                            )
                                        elif _it == "function_call_output":
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "function_call_output",
                                                    "call_id": _item["call_id"],
                                                    "output": _item["output"],
                                                }
                                            )
                                elif _evt_type == "response.compaction.completed" and event.get(
                                    "summary"
                                ):
                                    # A real compaction landed; the completed event clears
                                    # the up-front spinner, so drop the pending flag and
                                    # skip the stream-end `failed` fallback.
                                    _sdk_compact_inprogress.discard(conv_id)
                                    if await _handle_harness_compaction(conv_id, event):
                                        del _text_acc[:_text_acc_before_tool]
                                        _text_acc_before_tool = 0

                                if is_action_required(event):
                                    tool_name = get_tool_name(event)
                                    is_mcp = tool_name in _mcp_tool_names
                                    _spec_for_dispatch_hint = _turn_spec or _unwrap_resolved_spec(
                                        _session_spec_cache.get(conv_id)
                                    )
                                    _is_spec_local = _is_spec_local_native_python_tool(
                                        _spec_for_dispatch_hint,
                                        tool_name,
                                    )
                                    if (
                                        not _is_spec_local
                                        and not is_mcp
                                        and not should_dispatch_locally(
                                            tool_name, _spec_for_dispatch_hint
                                        )
                                    ):
                                        (
                                            _spec_for_dispatch_hint_entry,
                                            _lazy_hint_err,
                                        ) = await _resolve_turn_spec_lazy()
                                        if _lazy_hint_err is None:
                                            _spec_for_dispatch_hint = _unwrap_resolved_spec(
                                                _spec_for_dispatch_hint_entry
                                            )
                                            _is_spec_local = _is_spec_local_native_python_tool(
                                                _spec_for_dispatch_hint,
                                                tool_name,
                                            )
                                    _should_dispatch = _should_dispatch_tool_locally(
                                        tool_name,
                                        dispatch=dispatch,
                                        is_mcp=is_mcp,
                                        is_runner_builtin=should_dispatch_locally(
                                            tool_name, _spec_for_dispatch_hint
                                        ),
                                        is_spec_local=_is_spec_local,
                                    )
                                    if _should_dispatch and _response_id:
                                        _defer_publish = True
                                        (
                                            _spec_for_dispatch_entry,
                                            _lazy_err,
                                        ) = await _resolve_turn_spec_lazy()
                                        if _lazy_err is not None:
                                            _err_type, _err_msg = _lazy_err
                                            _fail = _response_failed_payload(
                                                {"message": _err_msg, "type": _err_type},
                                                input_identity=turn_input_identity,
                                            )
                                            _publish_event(conv_id, _fail)
                                            _on_proxy_stream_end(
                                                conv_id,
                                                error={
                                                    "message": _err_msg,
                                                    "type": _err_type,
                                                },
                                                owner_response_id=_response_id,
                                            )
                                            yield _response_failed_event(
                                                {"message": _err_msg, "type": _err_type},
                                                input_identity=turn_input_identity,
                                            )
                                            return
                                        _local_tool_workdir = _resolved_workdir_for_spec(
                                            _spec_for_dispatch_entry,
                                            runner_workspace,
                                        )
                                        _spec_for_dispatch = _unwrap_resolved_spec(
                                            _spec_for_dispatch_entry
                                        )
                                        _dispatch_workspace = await _session_runtime_cwd(conv_id)
                                        event[_RUNNER_DISPATCHED_FIELD] = True
                                        raw_sse_bytes = _encode_sse_event(event)
                                        _agent_id_for_dispatch = cast(
                                            str | None, body.get("agent_id")
                                        )
                                        _caller_user_id = body.get("caller_user_id")
                                        _dispatch_mcp = ProxyMcpManager(
                                            conv_id,
                                            server_client,
                                            claude_sdk_preapproved=functools.partial(
                                                manager.claude_sdk_preapproved, conv_id, client
                                            )
                                            if harness_name == "claude-sdk"
                                            and tool_name
                                            in (
                                                "sys_scheduled_task_create",
                                                "sys_scheduled_task_update",
                                                "sys_watch_set",
                                                "sys_reminder_set",
                                            )
                                            else None,
                                            factory_role_automation=_factory_role_automation(
                                                conv_id
                                            ),
                                            turn_context=McpTurnContext.from_input(
                                                _response_id, turn_input_identity
                                            ),
                                            publish_event=_publish_event,
                                            execution_registry=mcp_execution_registry,
                                            reattach_client_factory=mcp_reattach_client_factory,
                                            compaction_admission_guard=_compaction_origin_guard(
                                                conv_id, _owns_live_turn
                                            ),
                                        )
                                        _dispatch_tasks.append(
                                            _asyncio.create_task(
                                                dispatch_tool_locally(
                                                    tool_name=tool_name,
                                                    call_id=get_call_id(event),
                                                    invocation_id=get_item_id(event) or None,
                                                    arguments=get_arguments(event),
                                                    response_id=_response_id,
                                                    harness_client=client,
                                                    server_client=server_client,
                                                    terminal_registry=terminal_registry,
                                                    resource_registry=resource_registry,
                                                    agent_spec=_spec_for_dispatch,
                                                    conversation_id=conv_id,
                                                    task_id=_omnigent_task_id or _response_id,
                                                    agent_id=_agent_id_for_dispatch,
                                                    agent_name=cast(str | None, body.get("model")),
                                                    runner_workspace=_dispatch_workspace,
                                                    local_tool_workdir=_local_tool_workdir,
                                                    mcp_manager=cast(
                                                        "RunnerMcpManager", _dispatch_mcp
                                                    ),
                                                    session_inbox=_session_inboxes.get(conv_id),
                                                    session_async_tasks=_session_async_tasks.get(
                                                        conv_id
                                                    ),
                                                    publish_event=_publish_event,
                                                    filesystem_registry=filesystem_registry,
                                                    effective_harness=harness_name,
                                                    wake_on_async_result=_wake_on_async_result,
                                                    caller_user_id=(
                                                        _caller_user_id
                                                        if isinstance(_caller_user_id, str)
                                                        else None
                                                    ),
                                                )
                                            )
                                        )
                                        _dispatch_tasks[-1].add_done_callback(
                                            functools.partial(
                                                _recover_failed_tool_dispatch,
                                                conv_id=conv_id,
                                                response_id=_response_id,
                                            )
                                        )

                                if _evt_type == "policy_evaluation.requested":
                                    _eval_id = event.get("evaluation_id", "")
                                    _eval_phase = event.get("phase", "")
                                    _eval_data = event.get("data") or {}
                                    _dispatch_tasks.append(
                                        _asyncio.create_task(
                                            _evaluate_policy_via_omnigent(
                                                server_client=server_client,
                                                harness_client=client,
                                                conversation_id=conv_id,
                                                evaluation_id=_eval_id,
                                                phase=_eval_phase,
                                                data=_eval_data,
                                                factory_role_automation=_factory_role_automation(
                                                    conv_id
                                                ),
                                                # A dead verdict-delivery channel
                                                # parks the harness turn forever;
                                                # route it to the recovery entry,
                                                # binding THIS turn's response id
                                                # so a delayed failure can't cancel
                                                # a newer turn (ownership gate).
                                                on_delivery_failure=functools.partial(
                                                    _resync_turn_state_on_delivery_failure,
                                                    response_id=_response_id,
                                                ),
                                            )
                                        )
                                    )
                                    continue

                                if _evt_type == "harness.model_options":
                                    # An ACP agent's own model list, kept by the
                                    # server for the session's picker. Never relayed.
                                    _advertised = event.get("models")
                                    if isinstance(_advertised, list):
                                        # Detached: the turn does not wait for it.
                                        report_acp_model_options(
                                            server_client,
                                            session_id=conv_id,
                                            models=_advertised,
                                            background=_background_tasks,
                                        )
                                    continue

                                if _evt_type == "subagent.started":
                                    # A harness reported spawning a sub-agent; mint
                                    # a child session so it shows in the Subagents
                                    # panel. Swallowed (never relayed to clients).
                                    # The mint task heads the child's post chain, so
                                    # its tool calls and summary land after it.
                                    _sa_key = event.get("child_key", "")
                                    if isinstance(_sa_key, str) and _sa_key:
                                        _sa_start_future: _asyncio.Future[str] = (
                                            _asyncio.get_running_loop().create_future()
                                        )
                                        _subagent_child_futures[_sa_key] = _sa_start_future
                                        _subagent_titles[_sa_key] = event.get("title", "")
                                        _sa_mint_task = _asyncio.create_task(
                                            _mint_acp_subagent_child(
                                                server_client,
                                                parent_id=conv_id,
                                                child_key=_sa_key,
                                                title=event.get("title", ""),
                                                task=event.get("task", ""),
                                                child_id_future=_sa_start_future,
                                            )
                                        )
                                        _subagent_post_chains[_sa_key] = _sa_mint_task
                                        _dispatch_tasks.append(_sa_mint_task)
                                    continue

                                if _evt_type == "subagent.tool_call":
                                    # A tool call the sub-agent ran; append it to the
                                    # child's transcript, chained after the child's
                                    # previous post so it stays ordered.
                                    _sa_tc_key = event.get("child_key", "")
                                    _sa_tc_future = (
                                        _subagent_child_futures.get(_sa_tc_key)
                                        if isinstance(_sa_tc_key, str)
                                        else None
                                    )
                                    if _sa_tc_future is not None:
                                        _sa_tc_task = _chain_acp_subagent_post(
                                            _subagent_post_chains.get(_sa_tc_key),
                                            _post_acp_subagent_tool_call(
                                                server_client,
                                                child_key=_sa_tc_key,
                                                call_id=event.get("call_id", ""),
                                                name=event.get("name", "tool"),
                                                arguments=event.get("arguments", ""),
                                                child_id_future=_sa_tc_future,
                                                title=_subagent_titles.get(_sa_tc_key, ""),
                                            ),
                                        )
                                        _subagent_post_chains[_sa_tc_key] = _sa_tc_task
                                        _dispatch_tasks.append(_sa_tc_task)
                                    continue

                                if _evt_type == "subagent.completed":
                                    _sa_done_key = event.get("child_key", "")
                                    _sa_done_future = (
                                        _subagent_child_futures.get(_sa_done_key)
                                        if isinstance(_sa_done_key, str)
                                        else None
                                    )
                                    if _sa_done_future is not None:
                                        _sa_done_task = _chain_acp_subagent_post(
                                            _subagent_post_chains.get(_sa_done_key),
                                            _complete_acp_subagent_child(
                                                server_client,
                                                child_key=_sa_done_key,
                                                ok=bool(event.get("ok", True)),
                                                summary=event.get("summary", ""),
                                                child_id_future=_sa_done_future,
                                                title=_subagent_titles.get(_sa_done_key, ""),
                                            ),
                                        )
                                        _subagent_post_chains[_sa_done_key] = _sa_done_task
                                        _dispatch_tasks.append(_sa_done_task)
                                    continue

                            if event is None:
                                yield raw_sse_bytes
                                continue
                            if (
                                event.get("type") in _INPUT_LIFECYCLE_EVENT_TYPES
                                or (
                                    event.get("type") == "response.heartbeat"
                                    and event.get("input_held") is True
                                )
                            ) and turn_input_identity:
                                event.update(turn_input_identity)
                                if data_index is not None:
                                    frame_lines[data_index] = f"data: {_json.dumps(event)}"
                                    raw_sse_bytes = ("\n".join(frame_lines) + "\n\n").encode()
                            if not _defer_publish and event.get("type") != "response.created":
                                elicitation_id = event.get("elicitation_id")
                                if isinstance(elicitation_id, str):
                                    if event.get("type") == "response.elicitation_request":
                                        params = event.get("params")
                                        # The executor adapter stamps permissions and questions
                                        # that await this turn's ctx.elicit with this policy name.
                                        sdk_permission = (
                                            isinstance(params, dict)
                                            and params.get("policy_name")
                                            == "claude_sdk_permission"
                                        )
                                        if sdk_permission or elicitation_id.startswith(
                                            "elicit_claude_mcp_"
                                        ):
                                            _sdk_turn_elicitations.add(elicitation_id)
                                    elif event.get("type") == "response.elicitation_resolved":
                                        _sdk_turn_elicitations.discard(elicitation_id)
                                _publish_event(conv_id, event)
                            if dispatch is not None and event.get(_RUNNER_DISPATCHED_FIELD):
                                pass
                            else:
                                yield raw_sse_bytes

                if terminal_event := await _finish_harness_stream():
                    yield _encode_sse_event(terminal_event)

            except _ContextWindowOverflow as overflow:
                if not _owns_live_turn():
                    _report_held_refusal()
                    return
                _report_held_refusal()
                _error = {
                    "code": "context_length_exceeded",
                    "message": overflow.detail_message
                    or (
                        f"Context window exceeded: {overflow.actual_tokens} tokens "
                        f"> {overflow.max_tokens} max"
                    ),
                    "type": "_ContextWindowOverflow",
                }
                _overflow_fail = _response_failed_payload(
                    _error,
                    source="llm",
                    input_identity=turn_input_identity,
                )
                _publish_event(conv_id, _overflow_fail)
                _on_proxy_stream_end(conv_id, error=_error, owner_response_id=_response_id)
                yield _response_failed_event(
                    _error,
                    source="llm",
                    input_identity=turn_input_identity,
                )

            except (httpx.HTTPError, RuntimeError) as exc:
                if not _owns_live_turn():
                    _report_held_refusal()
                    _logger.warning(
                        "Retired harness stream failed for %s; preserving the newer turn",
                        conv_id,
                        exc_info=True,
                        extra=debug_event(
                            "retired_harness_stream_failed",
                            session_id=conv_id,
                            response_id=_response_id,
                            turn_epoch=stream_turn_epoch,
                            current_turn_epoch=_turn_bind_epoch.get(conv_id, 0),
                            exception_type=type(exc).__name__,
                        ),
                    )
                    return
                if isinstance(exc, httpx.HTTPError) and _terminal_response_type is not None:
                    if terminal_event := await _finish_harness_stream():
                        yield _encode_sse_event(terminal_event)
                    return
                # A refusal kept before the stream broke still reports its message undelivered.
                _report_held_refusal()
                if (
                    conv_id in _clean_terminal_exit_responses
                    and _clean_terminal_exit_responses[conv_id] == _response_id
                ):
                    _clean_terminal_exit_responses.pop(conv_id)
                    _on_proxy_stream_end(conv_id, owner_response_id=_response_id, cancelled=True)
                    if _response_id is not None:
                        cancelled_event = {
                            "type": "response.cancelled",
                            "response": {
                                **_response_data,
                                "status": "cancelled",
                                "completed_at": int(time.time()),
                            },
                            **turn_input_identity,
                        }
                        _publish_event(conv_id, cancelled_event)
                        yield _encode_sse_event(cancelled_event)
                    return
                _exit_error = _required_terminal_exit_errors.pop(conv_id, None)
                if _exit_error is not None:
                    # The runner ended this stream itself: the session's required
                    # terminal exited and its handler released the harness
                    # subprocess, closing this client mid-read. Report the exit
                    # and its pane diagnostics, not the transport symptom.
                    _logger.warning(
                        "harness stream for %s ended by required terminal exit: %s: %s",
                        conv_id,
                        type(exc).__name__,
                        exc,
                        extra={
                            "session_id": conv_id,
                            "event_name": "harness_stream_ended_by_terminal_exit",
                            "attributes": {
                                "harness": harness_name,
                                "response_id": _response_id,
                                "exception_type": type(exc).__name__,
                            },
                        },
                    )
                    # The status event's code is derived from ``type``.
                    _error = {**_exit_error, "type": _exit_error["code"]}
                else:
                    # Name the type as well as the text: the messageless httpx
                    # errors otherwise log a trailing colon and nothing, so one
                    # signature covered every transport cause.
                    _logger.exception(
                        "proxy stream connection error for %s: %s: %s",
                        conv_id,
                        type(exc).__name__,
                        exc,
                        extra={
                            "session_id": conv_id,
                            "event_name": "harness_stream_failed",
                            "attributes": {
                                "harness": harness_name,
                                "response_id": _response_id,
                                "exception_type": type(exc).__name__,
                            },
                        },
                    )
                    _error = {
                        "code": "connection_error",
                        "message": _harness_stream_failure_message(conv_id, exc),
                        "type": type(exc).__name__,
                    }
                _http_fail = _response_failed_payload(
                    _error,
                    source="harness",
                    input_identity=turn_input_identity,
                )
                _publish_event(conv_id, _http_fail)
                _on_proxy_stream_end(conv_id, error=_error, owner_response_id=_response_id)
                yield _response_failed_event(
                    _error,
                    source="harness",
                    input_identity=turn_input_identity,
                )

            except asyncio.CancelledError:
                if conv_id in _desynced_sessions:
                    # A respawn or model-switch resync tore the turn down: a kept refusal
                    # still reports its message undelivered. Stop and interrupt don't cancel
                    # this stream; they drop the message and finalization reports it.
                    _report_held_refusal()
                raise
            finally:
                # A dead harness cannot run its elicitation awaiter's finally block.
                # Only this stream's SDK tools died; other approval owners may survive.
                for elicitation_id in _sdk_turn_elicitations:
                    _publish_event(
                        conv_id,
                        {
                            "type": "response.elicitation_resolved",
                            "elicitation_id": elicitation_id,
                            "reason": "unanswered",
                        },
                    )
                if acceptance_request is not None:
                    _subagent_work.finish_subagent_child_acceptance(acceptance_request)

        return StreamingResponse(
            proxy_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _resolve_runner_approval(
        conversation_id: str,
        elicitation_id: str,
        action: str,
        content: Any,
        resolved_by: Any,
        *,
        require_session_match: bool = False,
    ) -> bool:
        """Keep verdict attribution and turn control consistent across answer transports."""
        from omnigent.runner.tool_dispatch import deferred_wake_actor_enabled

        # A detached workflow's answer is a message, not a denial of the current turn.
        answer_by_message = answer_arrives_as_message(str(elicitation_id))
        actor = (
            resolved_by
            if isinstance(resolved_by, str) and resolved_by and deferred_wake_actor_enabled()
            else None
        )
        answer = content if isinstance(content, dict) else None
        if require_session_match:
            runner_owned_approval = pending_approvals.resolve_pending(
                conversation_id, elicitation_id, action == "accept", answer, resolved_by=actor
            )
            if not runner_owned_approval:
                return False
        else:
            runner_owned_approval = pending_approvals.resolve(
                elicitation_id, action == "accept", answer, resolved_by=actor
            )
        # Native dialogs consume their own declines unless a runner-owned tool is waiting.
        native_dialog = str(elicitation_id).startswith(
            ("elicit_pi_", "elicit_claude_mcp_", "elicit_codex_hooks_")
        )
        if (
            action == "decline"
            and not answer_by_message
            and _session_harness_name(conversation_id) != "antigravity-native"
            and (runner_owned_approval or not native_dialog)
            and process_manager is not None
        ):
            try:
                client = await process_manager.get_client(conversation_id, "any")
                await client.post(
                    f"/v1/sessions/{conversation_id}/events",
                    json={"type": "interrupt"},
                    timeout=5.0,
                )
            except Exception:  # noqa: BLE001 - best-effort; the verdict is already committed
                pass
        return runner_owned_approval

    @app.post("/v1/sessions/{conversation_id}/elicitations/{elicitation_id}/resolve")
    async def resolve_pending_elicitation(
        conversation_id: str, elicitation_id: str, body: PendingElicitationAnswer
    ) -> dict[str, str]:
        if body.deadline_epoch is not None and time.time() >= body.deadline_epoch:
            return {"outcome": "not_delivered"}
        accepted = await _resolve_runner_approval(
            conversation_id,
            elicitation_id,
            body.result.action,
            body.result.content,
            body.resolved_by,
            require_session_match=True,
        )
        return {"outcome": "accepted" if accepted else "stale"}

    @app.post("/v1/sessions/{conversation_id}/events")
    async def post_session_events(
        conversation_id: str,
        request: Request,
        stream: bool = Query(default=False),
    ) -> Response:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": (
                        "Runner /v1/sessions/{conv}/events needs a HarnessProcessManager; "
                        "build with create_runner_app(process_manager=...) "
                        "after calling await mgr.start()."
                    ),
                },
            )

        body = await request.json()
        if isinstance(body, dict):
            from omnigent.harnesses.codex_native.shell_input import (
                CODEX_SHELL_AUTHORIZED_HEADER,
                shell_command_from_input,
            )

            # Only the authenticated server transport can authorize direct shell
            # execution; legacy or caller-supplied body fields confer no authority.
            body.pop("authorized_native_shell_command", None)
            if request.headers.get(CODEX_SHELL_AUTHORIZED_HEADER) == "1":
                authorized_command = shell_command_from_input(body.get("content"))
                if authorized_command is not None:
                    body["authorized_native_shell_command"] = authorized_command
        body_type = body.get("type") if isinstance(body, dict) else None
        if isinstance(body, dict) and body_type in ("message", "child_question"):
            set_remote_child_questions_available(body.get("child_questions_to_parent"))
        if isinstance(body, dict):
            from omnigent.runner.chrome_browser_agent_routing import (
                apply_host_chrome_answer,
                record_chrome_browser_answer,
            )
            from omnigent.tools.browser_agent_tools import (
                CHROME_BROWSER_TURN_KEY,
                HOST_CHROME_AGENT_TOOLS_TURN_KEY,
            )

            await apply_host_chrome_answer(
                server_client, body.get(HOST_CHROME_AGENT_TOOLS_TURN_KEY)
            )
            record_chrome_browser_answer(server_client, body.get(CHROME_BROWSER_TURN_KEY))
        _logger.info(
            "post_session_events: conv=%s type=%s active=%s buffer_len=%d content_types=%s "
            "model_override=%s",
            conversation_id,
            body_type,
            conversation_id in _active_turns,
            len(_session_message_buffers.get(conversation_id, [])),
            [b.get("type") for b in body.get("content", []) if isinstance(b, dict)]
            if isinstance(body, dict)
            else "N/A",
            body.get("model_override") if isinstance(body, dict) else None,
            extra={"session_id": conversation_id},
        )
        if body_type == "child_question":
            from omnigent.harness_plugins import harness_capabilities
            from omnigent.runner.subagent_work import enqueue_child_question

            if not child_questions_stamp():
                return Response(status_code=204)
            harness = _session_harness_name(conversation_id)
            if harness is None:
                return Response(status_code=204)
            capabilities = harness_capabilities().get(harness)
            if capabilities is None or not capabilities.parent_answerable_questions:
                return Response(status_code=204)
            spec_entry = await _resolve_session_spec_entry(conversation_id)
            from omnigent.runner.tool_dispatch import _ungranted_tool_reason

            if (
                _ungranted_tool_reason(
                    "sys_session_answer_question", _unwrap_spec_entry(spec_entry), harness
                )
                is not None
            ):
                return Response(status_code=204)
            if harness in ("claude-native", "codex-native"):
                await _ensure_comment_relay_started(conversation_id, await_notify=True)
                binding = _session_comment_relays.get(conversation_id)
                if binding is None or not binding.child_questions_available:
                    return Response(status_code=204)
            delivery = enqueue_child_question(conversation_id, body)
            if delivery is None:
                return Response(status_code=409)
            if delivery == "queued":
                _latest_child_questions[conversation_id] = body
                _schedule_question_wake(conversation_id, body)
            return JSONResponse(
                {"child_question": body["generation"], "parent_answerable_questions": True}
            )

        if body_type == "codex_side_chat_resume":
            from websockets.exceptions import WebSocketException

            from omnigent.harnesses.codex_native import side_chat

            child_session_id = body.get("codex_side_session_id")
            if not isinstance(child_session_id, str) or not child_session_id.strip():
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "Missing side-chat session id.",
                    },
                )
            try:
                bridge_dir = await _codex_native_bridge_dir_for_session(conversation_id)
                await side_chat.resume_side_chat(bridge_dir, child_session_id)
            except side_chat.SideChatValidationError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "This session is not a side chat of the active Codex parent.",
                    },
                )
            except (
                RuntimeError,
                OSError,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                WebSocketException,
            ):
                _logger.warning(
                    "Codex side-chat resume failed: conv=%s child=%s",
                    conversation_id,
                    child_session_id,
                    exc_info=True,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_unavailable",
                        "detail": "The Codex side chat could not be resumed; try again.",
                    },
                )
            return JSONResponse(status_code=200, content={"resumed": True})
        _side_thread_id = body.get("codex_side_thread_id") if isinstance(body, dict) else None
        if _side_thread_id:
            # Side-chat controls use the parent's bridge but target the child's
            # thread, leaving the parent's turn and message buffer untouched.
            from websockets.exceptions import WebSocketException

            from omnigent.harnesses.codex_native import side_chat
            from omnigent.harnesses.codex_native.app_server import (
                CodexAppServerResponseError,
                client_for_transport,
            )

            _side_turn_id = body.get("codex_side_turn_id")
            _side_text = ""
            if body_type == "interrupt":
                if not isinstance(_side_turn_id, str) or not _side_turn_id:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_request",
                            "detail": "Missing side-chat turn id.",
                        },
                    )
            else:
                _side_text = side_chat.side_chat_text_from_content(
                    body.get("content") if isinstance(body, dict) else None
                )
                if not _side_text:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_request",
                            "detail": "side chat message had no text",
                        },
                    )
            _side_state = await _codex_native_bridge_state_for_session(
                conversation_id, action="side chat turn"
            )
            if _side_state is None:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_no_bridge",
                        "detail": "Codex /side follow-up requires a loaded parent Codex bridge.",
                    },
                )
            _side_client = client_for_transport(
                _side_state.socket_path, client_name="omnigent-codex-native-runner"
            )
            try:
                await _side_client.connect()
                if body_type == "interrupt":
                    await side_chat.interrupt_side_turn(
                        _side_client, str(_side_thread_id), _side_turn_id
                    )
                else:
                    await side_chat.submit_side_turn(
                        _side_client,
                        str(_side_thread_id),
                        _side_text,
                        transport=_side_state.socket_path,
                        model=body.get("model_override"),
                        effort=body.get("reasoning_effort"),
                        reset_effort="reasoning_effort" in body
                        and body["reasoning_effort"] is None,
                    )
            except CodexAppServerResponseError as exc:
                # Codex refused the turn (e.g. typing into a multi-agent-v2
                # sub-agent, or a thread that no longer exists).
                _rpc_message = exc.message or str(exc)
                _missing = "thread not found" in _rpc_message.casefold()
                _logger.warning(
                    "Codex side-chat turn rejected: conv=%s thread=%s error=%s",
                    conversation_id,
                    _side_thread_id,
                    exc,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=404 if _missing else 409,
                    content={
                        "error": "codex_side_chat_not_found"
                        if _missing
                        else "codex_side_chat_rejected",
                        "detail": _rpc_message,
                    },
                )
            except side_chat.SideChatEffortUnavailable:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_side_chat_settings_unavailable",
                        "detail": (
                            "Could not resolve the side chat's default effort. "
                            "Select an explicit effort and retry."
                        ),
                    },
                )
            except (ConnectionError, OSError, TimeoutError, WebSocketException) as exc:
                _logger.warning(
                    "Codex side-chat app-server unreachable: conv=%s thread=%s error=%r",
                    conversation_id,
                    _side_thread_id,
                    exc,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_unavailable",
                        "detail": "The Codex app-server connection was lost; try again.",
                    },
                )
            finally:
                await _side_client.close()
            return Response(status_code=202)
        if body_type == "message" and isinstance(body, dict):
            # A codex /side command opens a side chat; it must not run a turn
            # here. Starting one publishes a "running" edge for this session,
            # and the fork's settling edges belong to the child — idle is
            # forwarder-owned for codex-native — so nothing would ever clear it
            # and the chat would sit on "Working…" for good.
            from omnigent.harnesses.codex_native import side_chat as _side_chat

            _side_question = (
                _side_chat.side_chat_question_from_content(body.get("content"))
                if _session_harness_name(conversation_id) == _CODEX_NATIVE_HARNESS
                else None
            )
            if _side_question is not None:
                _side_chat.request_side_chat(
                    await _codex_native_bridge_dir_for_session(conversation_id),
                    _side_question,
                )
                _logger.info(
                    "Codex /side recorded without starting a turn: conv=%s",
                    conversation_id,
                    extra={"session_id": conversation_id},
                )
                return Response(status_code=202)
        if body_type == "message" or body_type is None:
            if not isinstance(body, dict):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "session message body must be a JSON object",
                    },
                )
            message_body = _TurnMessage(body, current_scheduled_run())
            message_body["conversation_id"] = conversation_id

            if _is_native_harness(conversation_id):
                resource_registry.note_session_turn_started(conversation_id)

            _seq = _ingest_next_seq.get(conversation_id, 0)
            _ingest_next_seq[conversation_id] = _seq + 1
            _cond = _ingest_cond.get(conversation_id)
            if _cond is None:
                _cond = asyncio.Condition()
                _ingest_cond[conversation_id] = _cond
            async with _cond:
                while _ingest_now_serving.get(conversation_id, 0) != _seq:
                    await _cond.wait()
            turn_started = False
            try:
                accepted = _message_already_taken(conversation_id, message_body)
                if accepted is not None:
                    _logger.info(
                        "post_session_events: dropping repeated forward conv=%s pending_id=%s",
                        conversation_id,
                        message_body.get("pending_id"),
                        extra={"session_id": conversation_id},
                    )
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "duplicate",
                            "detail": "Message already accepted.",
                            **(
                                {"accepted_delivery_attempt_id": accepted.delivery_attempt_id}
                                if accepted.delivery_attempt_id is not None
                                else {}
                            ),
                        },
                    )
                _raw_content = message_body.get("content")
                if isinstance(_raw_content, list):
                    message_body["content"] = await _resolve_forwarded_message_content(
                        _raw_content,
                        session_id=conversation_id,
                        server_client=server_client,
                    )

                if conversation_id in _active_turns:
                    _native = _is_native_harness(conversation_id)
                    _awaiting_approval = pending_approvals.has_pending(conversation_id)
                    _can_forward = (
                        not _native
                        and not _awaiting_approval
                        and conversation_id in _live_response_id
                    )
                    if _can_forward:
                        message_body["injection_id"] = f"inj_{uuid.uuid4().hex[:16]}"
                    _logger.info(
                        "post_session_events: buffering message for active turn conv=%s "
                        "native=%s awaiting_approval=%s",
                        conversation_id,
                        _native,
                        _awaiting_approval,
                        extra={"session_id": conversation_id},
                    )
                    _session_message_buffers.setdefault(
                        conversation_id,
                        [],
                    ).append(message_body)
                    _remember_taken_input(conversation_id, message_body)
                    if _can_forward and process_manager is not None:
                        try:
                            _hc = await process_manager.get_client(conversation_id, "any")
                            _injection_resp = await _hc.post(
                                f"/v1/sessions/{conversation_id}/events",
                                json=message_body,
                                timeout=5.0,
                            )
                            if _injection_resp.status_code >= 400:
                                _logger.warning(
                                    "post_session_events: mid-turn injection forward rejected "
                                    "conv=%s status=%s body=%s",
                                    conversation_id,
                                    _injection_resp.status_code,
                                    _response_body_preview(_injection_resp),
                                    extra={"session_id": conversation_id},
                                )
                            else:
                                _logger.debug(
                                    "post_session_events: mid-turn injection forward accepted "
                                    "conv=%s status=%s",
                                    conversation_id,
                                    _injection_resp.status_code,
                                    extra={"session_id": conversation_id},
                                )
                        except (TimeoutError, httpx.HTTPError, RuntimeError):
                            _logger.debug(
                                "mid-turn injection forward failed for %s; "
                                "LLM will see message on next turn",
                                conversation_id,
                                exc_info=True,
                                extra={"session_id": conversation_id},
                            )
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "buffered",
                            "detail": ("Message buffered; active turn will process it."),
                        },
                    )

                if _session_harness_name(conversation_id) == "claude-native":
                    pending_bridge_dir = None
                    has_queued_messages = bool(_session_message_buffers.get(conversation_id))
                    if not has_queued_messages:
                        pending_bridge_dir = await _pending_claude_prompt_bridge_dir(
                            conversation_id
                        )
                    if has_queued_messages or pending_bridge_dir is not None:
                        if conversation_id not in _session_histories:
                            _session_histories[conversation_id] = await _load_history_as_input(
                                conversation_id,
                                drop_item_id=message_body.get("persisted_item_id"),
                            )
                        _session_message_buffers.setdefault(conversation_id, []).append(
                            message_body
                        )
                        _remember_taken_input(conversation_id, message_body)
                        _start_claude_prompt_waiter(conversation_id, pending_bridge_dir)
                        _logger.info(
                            "post_session_events: buffering message for pending Claude prompt "
                            "conv=%s",
                            conversation_id,
                            extra={"session_id": conversation_id},
                        )
                        return JSONResponse(
                            status_code=202,
                            content={
                                "status": "buffered",
                                "detail": (
                                    "Message buffered until the Databricks sign-in completes."
                                    if _message_held_for_sign_in(conversation_id)
                                    else "Message buffered until the pending prompt is resolved."
                                ),
                            },
                        )

                new_item = _history_message_from_body(message_body)
                if conversation_id in _session_histories:
                    _session_histories[conversation_id].append(new_item)
                elif _is_native_harness(conversation_id):
                    # Native harnesses mirror their own transcript and take only the latest input.
                    _session_histories[conversation_id] = [new_item]
                else:
                    persisted_item_id = message_body.get("persisted_item_id")
                    loaded = await _load_history_as_input(
                        conversation_id,
                        drop_item_id=persisted_item_id,
                    )
                    loaded.append(new_item)
                    _session_histories[conversation_id] = loaded

                _begin_turn_slot(conversation_id, message_body)
                turn_started = True
                _logger.info(
                    "post_session_events: starting background turn conv=%s",
                    conversation_id,
                    extra={"session_id": conversation_id},
                )

                _publish_turn_status(conversation_id, "running")

                if stream:
                    response = await _stream_message_to_harness(message_body, conversation_id)
                    if not isinstance(response, StreamingResponse):
                        _forget_refused_input(conversation_id, message_body)
                        _on_proxy_stream_end(
                            conversation_id,
                            error=_harness_error_response_error(response),
                        )
                    return response

                _turn_task = asyncio.create_task(
                    _run_turn_bg(message_body, conversation_id),
                    name=f"turn-{conversation_id}",
                )
                _active_turns[conversation_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)

                return JSONResponse(
                    status_code=202,
                    content={
                        "status": "accepted",
                        "detail": "Turn started.",
                    },
                )
            except DatabricksAuthError as exc:
                # Without server credentials no history, attachment or spec request can succeed.
                detail = _client_safe_error_detail(exc, context="message intake")
                refusal = JSONResponse(
                    status_code=503,
                    content={
                        "error": "runner_credentials_unavailable",
                        "detail": _with_credential_remedy(exc, detail),
                    },
                )
                if turn_started:
                    _forget_refused_input(conversation_id, message_body)
                    _on_proxy_stream_end(
                        conversation_id, error=_harness_error_response_error(refusal)
                    )
                return refusal
            finally:
                async with _cond:
                    _ingest_now_serving[conversation_id] = _seq + 1
                    _cond.notify_all()

        if body_type == "interrupt":
            _interrupt_began = time.monotonic()
            with _interrupting_compaction(conversation_id):
                await _cancel_session_compaction(conversation_id)
                # Stop fences even recovery initialization that has not arrived yet.
                _recovery_blocked_sessions.add(conversation_id)
                _cancel_claude_prompt_waiter(conversation_id)
                _harness = _session_harness_name(conversation_id)
                _had_live_turn = _has_live_turn(conversation_id)
                _interrupt_epoch = _turn_bind_epoch.get(conversation_id, 0)
                resource_registry.note_terminal_control_request(conversation_id, "interrupt")
                _interrupt_resp = await _native_interrupt_runner.interrupt(
                    _harness, conversation_id
                )
            if _interrupt_resp is not None:
                if _harness == "antigravity-native":
                    _settle_confirmed_antigravity_stop(
                        conversation_id,
                        _interrupt_resp,
                        had_live_turn=_had_live_turn,
                        epoch=_interrupt_epoch,
                    )
                return _interrupt_resp
            if _harness == "antigravity-native" and (
                not _had_live_turn or _turn_bind_epoch.get(conversation_id, 0) != _interrupt_epoch
            ):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "antigravity_native_interrupt_failed",
                        "detail": "The original turn was not confirmed stopped.",
                    },
                )
            if _harness != "antigravity-native":
                _had_live_turn = _has_live_turn(conversation_id)
            _cancel_response = await _cancel_inprocess_turn(
                conversation_id,
                settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S,
                require_stop_confirmation=_harness == "antigravity-native",
            )
            if _cancel_response is not None:
                return _cancel_response
            if _harness == "antigravity-native":
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "antigravity_native_interrupt_failed",
                        "detail": "agy's turn was not confirmed stopped.",
                    },
                )
            if _had_live_turn and _harness != "antigravity-native":
                # Other native handlers are best-effort; Antigravity's inner adapter
                # already returns a non-2xx when its RPC stop cannot be confirmed.
                _still_running = await _native_interrupt_runner.confirm_native_stop(
                    _harness, conversation_id, began=_interrupt_began
                )
                if _still_running is not None:
                    return _still_running
            if not _had_live_turn:
                _settle_stop_without_turn(conversation_id)
            else:
                await _settle_codex_native_stop(conversation_id)
            return Response(status_code=204)

        if body_type == "factory_input_receipt":
            input_id, source_id = body.get("input_stable_id"), body.get("source_id")
            if isinstance(input_id, str) and isinstance(source_id, str):
                for input_end in native_input_completions.match_claude(
                    conversation_id, input_id, source_id
                ):
                    _publish_event(conversation_id, input_end)
                if not native_input_completions.pending(conversation_id):
                    _disarm_native_completion(conversation_id)
            return Response(status_code=204)

        if body_type == "external_session_status":
            data = body.get("data") if isinstance(body, dict) else None
            status = data.get("status") if isinstance(data, dict) else None
            forwarded_output = data.get("output") if isinstance(data, dict) else None
            output = forwarded_output if isinstance(forwarded_output, str) else None
            delivery_ack: _SubagentDeliveryAck | None = None
            recovered_entry: _SubagentWorkEntry | None = None
            terminal_status = None
            edge_turn = (
                native_turn_response_id(data.get("response_id"))
                if isinstance(data, dict)
                else None
            )
            # The forwarder's id for this report, reused on its retries. A report with none,
            # from an older forwarder, keeps the legacy settlement behaviour.
            raw_report_id = data.get("report_id") if isinstance(data, dict) else None
            report_id = raw_report_id if isinstance(raw_report_id, str) and raw_report_id else None
            report_response_id = data.get("response_id") if isinstance(data, dict) else None
            # A report a dispatch took, by any path, is a repeat it answers.
            taken_by = (
                report_taken_by(conversation_id, report_id, report_response_id)
                if report_id is not None
                else None
            )

            def needs_own_entry() -> bool:
                return (
                    status in ("idle", "failed")
                    and report_id is not None
                    and taken_by is None
                    and refused_retry_needs_own_entry(
                        conversation_id, report_id, report_response_id
                    )
                )

            def owns_entry_after_await() -> bool:
                # Recovery may have taken this report during the await.
                nonlocal taken_by
                if report_id is not None:
                    taken_by = taken_by or report_taken_by(
                        conversation_id, report_id, report_response_id
                    )
                # A dispatch registered during recovery's read came after this report.
                late = recovered_entry is None and needs_own_entry()
                return taken_by is None and (own_entry or late)

            # Decided before recovery, which would give the retry an entry it can settle.
            own_entry = needs_own_entry()
            if status in ("idle", "failed"):
                recovered_entry = get_subagent_work(conversation_id)
                turn_outcome = data.get("turn_outcome") if isinstance(data, dict) else None
                if turn_outcome in ("completed", "cancelled", "failed"):
                    taken_before_recovery = taken_by
                    recovered_entry = await _ensure_subagent_work_entry(
                        conversation_id, keep_newer=report_id is not None
                    )
                    own_entry = owns_entry_after_await()
                    if (
                        report_id is not None
                        and taken_before_recovery is None
                        and taken_by is not None
                        and stale_message_turn_ack(conversation_id, edge_turn, taken_by)
                        is not None
                    ):
                        return Response(status_code=204)
                    terminal_status = turn_outcome
                elif (
                    status == "idle"
                    and not own_entry
                    and recovered_entry is not None
                    and recovered_entry.status == "cancelled"
                    and recovered_entry.cancellation_confirmed
                ):
                    # A bare idle retry cannot overwrite a confirmed abort while its parent
                    # inbox is still unavailable; one on its own entry isn't that dispatch's.
                    terminal_status = "cancelled"
                    output = recovered_entry.output
            if status in ("idle", "failed"):
                pr_reports.notify(conversation_id)
            if status in ("running", "waiting", "idle", "failed"):
                # Forwarders report these edges straight to the server, so record
                # them here too; the idle watchdog reads them for native turns.
                _record_native_pane_status(conversation_id, status)
                resource_registry.note_external_session_status(conversation_id, status)
                if status in ("running", "waiting"):
                    _forwarder_turn_open.add(conversation_id)
                else:
                    _forwarder_turn_open.discard(conversation_id)
                _resume_native_compaction_if_settled(conversation_id)
                if (
                    status == "idle"
                    and isinstance(data, dict)
                    and data.get("turn_completed") is True
                ):
                    # Stop already reached the server through the forwarder. Drop older
                    # unsent statuses so reconnect cannot reopen that completed turn.
                    queue = _session_event_queues.get(conversation_id)
                    if queue is not None:
                        retained = []
                        while not queue.empty():
                            queued = queue.get_nowait()
                            if (
                                not isinstance(queued, dict)
                                or queued.get("type") != "session.status"
                            ):
                                retained.append(queued)
                        for queued in retained:
                            queue.put_nowait(queued)
                if status in ("running", "waiting"):
                    note_message_turn_started(conversation_id, edge_turn)
                    note_subagent_child_start_reported(
                        conversation_id,
                        response_id=data.get("response_id")
                        if isinstance(data, dict) and isinstance(data.get("response_id"), str)
                        else None,
                    )
                elif status in ("idle", "failed"):
                    note_subagent_child_turn_settled(
                        conversation_id,
                        response_id=data.get("response_id")
                        if isinstance(data, dict) and isinstance(data.get("response_id"), str)
                        else None,
                    )
                child_status = (
                    "idle" if terminal_status == "completed" else terminal_status or status
                )
                _fan_out_child_delta_to_parent(
                    conversation_id,
                    {"type": "session.status", "status": child_status},
                    latest_assistant_text=output,
                    allow_history_preview_fallback=False,
                )
            settled = terminal_status or ("completed" if status == "idle" else "failed")
            # A report an entry of its own took, still unread, ranks on that entry, as on a
            # dispatch's: a failure replaces its completion. The child's dispatch is left.
            retry_ack = (
                settle_refused_retry(
                    conversation_id,
                    taken_by,
                    status=settled,
                    output=output or "Error: native sub-agent turn failed"
                    if settled == "failed"
                    else output,
                )
                if status in ("idle", "failed") and report_id is not None
                else None
            )
            if retry_ack is not None:
                if retry_ack.entry is not None and retry_ack.delivered_now:
                    _schedule_subagent_wake(retry_ack.entry)
                return _subagent_delivery_not_confirmed_response(
                    retry_ack, is_runner_known_subagent=True
                ) or Response(status_code=204)
            if (
                status in ("idle", "failed")
                and report_id is not None
                and stale_message_turn_ack(conversation_id, edge_turn, taken_by) is not None
            ):
                # A repeat of a report or turn a since-replaced dispatch answered settles
                # nothing and leaves the current dispatch's pending interrupt alone.
                return Response(status_code=204)
            turn_completed = data.get("turn_completed") if isinstance(data, dict) else None
            interrupt_pending = False
            interrupt_work_id: str | None = None
            # A report on its own entry isn't the current dispatch's, so it leaves that
            # dispatch's pending interrupt and cancellation fallback alone.
            if (
                status == "idle"
                and terminal_status is None
                and turn_completed is not True
                and not own_entry
            ):
                # An unconfirmed idle following an interrupt settles the
                # dispatch: the turn stopped early, so report ``cancelled``
                # with whatever output the edge carried instead of guessing
                # ``completed`` — or discarding a genuine result. Resolve the
                # pending interrupt only when it belongs to the dispatch now
                # registered: a stale record (its dispatch exited, or a new send
                # reused this child) must not capture this idle — for a legacy
                # harness that idle is the NEW dispatch's completion.
                _current_entry = get_subagent_work(conversation_id)
                interrupt_pending, interrupt_work_id = (
                    _native_interrupt_runner.resolve_pending_interrupt(
                        conversation_id,
                        _current_entry.work_id if _current_entry is not None else None,
                    )
                )
            ambiguous_idle = (
                status == "idle"
                and terminal_status is None
                and turn_completed is not True
                and not interrupt_pending
                and _native_turn_outcome_is_forwarder_confirmed(conversation_id)
            )
            if terminal_status is not None:
                if not own_entry:
                    _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                if terminal_status == "cancelled":
                    output = output or "[System: sub-agent interrupted]"
                elif terminal_status == "failed":
                    output = output or "Error: native sub-agent turn failed"
                delivery_ack = _mark_subagent_terminal_and_wake(
                    conversation_id,
                    status=terminal_status,
                    output=output if output is not None else "",
                    confirmed_completion=terminal_status == "completed",
                    confirmed_cancellation=terminal_status == "cancelled",
                    turn=edge_turn,
                    own_entry=own_entry,
                    taken_by=taken_by,
                    report_id=report_id,
                )
            elif ambiguous_idle:
                # This harness's forwarder marks genuine turn completions
                # (``turn_completed``), so a bare quiescence idle proves
                # nothing about the turn's outcome: record the pane status
                # above but settle no outcome. Mapping it to ``completed``
                # reported aborted turns as successes.
                entry = get_subagent_work(conversation_id)
                if entry is None or entry.status not in _SUBAGENT_TERMINAL_STATUSES:
                    return Response(status_code=204)
                # An already-settled outcome may still await parent delivery
                # (the forwarder's 503-retry contract): retry the recorded
                # result as-is. Re-reporting it as a fresh terminal edge would
                # let a provisional launch-timeout ``failed`` pass for the
                # child's own report and spend its flag.
                delivery_ack = _deliver_subagent_completion(entry)
                if delivery_ack.delivered_now:
                    _schedule_subagent_wake(entry)
            else:
                if status in ("idle", "failed"):
                    taken_before_recovery = taken_by
                    recovered_entry = await _ensure_subagent_work_entry(
                        conversation_id, keep_newer=report_id is not None
                    )
                    own_entry = owns_entry_after_await()
                    if (
                        report_id is not None
                        and taken_before_recovery is None
                        and taken_by is not None
                        and stale_message_turn_ack(conversation_id, edge_turn, taken_by)
                        is not None
                    ):
                        return Response(status_code=204)
                if status == "idle" and interrupt_pending:
                    # Interrupt with no confirming edge, resolved to the CURRENT
                    # dispatch (``resolve_pending_interrupt`` only reports pending
                    # when the recorded ``work_id`` matches). Bound to that
                    # dispatch so it cannot cancel a newer send.
                    delivery_ack = _mark_subagent_terminal_and_wake(
                        conversation_id,
                        status="cancelled",
                        output=output,
                        only_if_work_id=interrupt_work_id,
                        taken_by=taken_by,
                        report_id=report_id,
                    )
                elif status == "idle":
                    if not own_entry:
                        _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                    # Only a confirmed turn-end (``turn_completed``) may correct an
                    # optimistic grace-timer cancellation; a legacy harness's bare
                    # idle is unconfirmed and must not overturn it.
                    delivery_ack = _mark_subagent_terminal_and_wake(
                        conversation_id,
                        status="completed",
                        output=output if output is not None else "",
                        confirmed_completion=turn_completed is True,
                        turn=edge_turn,
                        own_entry=own_entry,
                        taken_by=taken_by,
                        report_id=report_id,
                    )
                elif status == "failed":
                    if not own_entry:
                        _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                    delivery_ack = _mark_subagent_terminal_and_wake(
                        conversation_id,
                        status="failed",
                        output=output or "Error: native sub-agent turn failed",
                        turn=edge_turn,
                        own_entry=own_entry,
                        taken_by=taken_by,
                        report_id=report_id,
                    )
            if delivery_ack is not None:
                # An own entry is kept nowhere, so one not delivered is refused as entry-less.
                own_undelivered = own_entry and not delivery_ack.delivered
                if (
                    not own_undelivered
                    and delivery_ack.entry is not None
                    and delivery_ack.reason == _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX
                    and await _parent_is_nested_subagent(delivery_ack.entry)
                ):
                    # Acknowledge instead of asking the forwarder to poll. The
                    # entry stays terminal and undelivered; it is handed over
                    # only if this runner ever creates the parent's inbox.
                    return Response(status_code=204)
                is_known = (
                    own_undelivered
                    or conversation_id in _session_sub_agent_names
                    or recovered_entry is not None
                )
                not_confirmed = _subagent_delivery_not_confirmed_response(
                    dataclasses.replace(delivery_ack, entry=None)
                    if own_undelivered
                    else delivery_ack,
                    is_runner_known_subagent=is_known,
                )
                if not_confirmed is not None:
                    if delivery_ack.entry is None and report_id is not None:
                        # Only a refused report is retried, and its retry may find a dispatch.
                        note_message_report_refused(conversation_id, report_id, edge_turn)
                    return not_confirmed
            return Response(status_code=204)

        if body_type == "stop_session":
            with _interrupting_compaction(conversation_id):
                await _cancel_session_compaction(conversation_id)
                _recovery_blocked_sessions.add(conversation_id)
                resource_registry.note_terminal_control_request(conversation_id, "stop_session")
                _cancel_claude_prompt_waiter(conversation_id)
                _harness = _session_harness_name(conversation_id)
                _had_live_turn = _has_live_turn(conversation_id)
                _interrupt_epoch = _turn_bind_epoch.get(conversation_id, 0)
                # Killing Claude's pane fails a turn still waiting to deliver into it;
                # mark that turn interrupted first so it ends cancelled, not failed.
                _cancels_turn = _harness == "claude-native" and isinstance(
                    _active_turns.get(conversation_id), asyncio.Task
                )
                if _cancels_turn:
                    _interrupted_sessions.add(conversation_id)
                _stop_resp = await _native_interrupt_runner.stop(_harness, conversation_id)
            if _stop_resp is not None:
                if _cancels_turn:
                    if _stop_resp.status_code == 204:
                        await _cancel_inprocess_turn(conversation_id)
                    else:
                        _interrupted_sessions.discard(conversation_id)
                elif _harness == "antigravity-native":
                    _settle_confirmed_antigravity_stop(
                        conversation_id,
                        _stop_resp,
                        had_live_turn=_had_live_turn,
                        epoch=_interrupt_epoch,
                    )
                return _stop_resp
            if _harness == "antigravity-native" and (
                not _had_live_turn or _turn_bind_epoch.get(conversation_id, 0) != _interrupt_epoch
            ):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "antigravity_native_interrupt_failed",
                        "detail": "The original turn was not confirmed stopped.",
                    },
                )
            if _harness != "antigravity-native":
                _had_live_turn = _has_live_turn(conversation_id)
            _cancel_response = await _cancel_inprocess_turn(
                conversation_id,
                settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S,
                require_stop_confirmation=_harness == "antigravity-native",
            )
            if _cancel_response is not None:
                return _cancel_response
            if _harness == "antigravity-native":
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "antigravity_native_interrupt_failed",
                        "detail": "agy's turn was not confirmed stopped.",
                    },
                )
            if not _had_live_turn:
                _settle_stop_without_turn(conversation_id)
            else:
                await _settle_codex_native_stop(conversation_id)
            return Response(status_code=204)

        if body_type == "effort_change":
            harness = _session_harness_name(conversation_id)
            effort = body.get("effort") if isinstance(body, dict) else None
            if (invalid := _invalid_effort_response(effort)) is not None:
                return invalid
            if harness == "codex-native":
                # The native handler remembers the applied effort only after
                # Codex confirms it; a refused reset must retain the old value.
                server_rolls_back = body.get("rollback_on_refusal") is True
                response = await _handle_codex_native_settings_update(
                    conversation_id,
                    {"effort": effort},
                    # An older server keeps a refused selection for the next turn.
                    legacy_server=not server_rolls_back,
                    allow_cold_start=body.get("cold_start_settings") is True,
                )
                if server_rolls_back and not (
                    200 <= response.status_code < 300 or response.status_code == 504
                ):
                    # Confirm the refusal was not kept, so the server may roll it back.
                    return _acknowledge_settings_rollback(response)
                return response
            # In-process harnesses apply the effort on their next turn, from the
            # forwarded turn body (see ``_turn_reasoning``).
            if effort:
                _session_reasoning_effort[conversation_id] = effort
            else:
                _session_reasoning_effort.pop(conversation_id, None)
            if harness in ("claude-native", "pi-native", "devin-native"):
                if harness == "pi-native":
                    return await _handle_pi_native_effort_change(
                        conversation_id,
                        effort,
                    )
                if harness == "devin-native":
                    return await _handle_devin_native_effort_change(
                        conversation_id,
                        effort,
                    )
                return await _handle_claude_native_effort_change(
                    conversation_id,
                    effort,
                )
            return Response(status_code=204)

        if body_type == "model_change":
            harness = _session_harness_name(conversation_id)
            if harness in (
                "claude-native",
                "codex-native",
                "cursor-native",
                "opencode-native",
                "kiro-native",
                "devin-native",
                "pi-native",
            ):
                model = body.get("model") if isinstance(body, dict) else None
                if model is not None and not isinstance(model, str):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'model' must be a string or null",
                        },
                    )
                if harness == "codex-native":
                    if model is None or not model.strip():
                        return Response(status_code=204)
                    settings: _JsonObject = {"model": model.strip()}
                    if "effort" in body:
                        effort = body["effort"]
                        if (invalid := _invalid_effort_response(effort)) is not None:
                            return invalid
                        settings["effort"] = effort
                    response = await _handle_codex_native_settings_update(
                        conversation_id,
                        settings,
                        legacy_server=body.get("rollback_on_refusal") is not True,
                        allow_cold_start=body.get("cold_start_settings") is True,
                    )
                    if "effort" in settings and 200 <= response.status_code < 300:
                        return JSONResponse({"codex_settings_applied": True})
                    return response
                if harness == "cursor-native":
                    return await _handle_cursor_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "opencode-native":
                    return await _handle_opencode_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "kiro-native":
                    return await _handle_kiro_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "devin-native":
                    return await _handle_devin_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "pi-native":
                    return await _handle_pi_native_model_change(
                        conversation_id,
                        model,
                    )
                return await _handle_claude_native_model_change(
                    conversation_id,
                    model,
                )
            return Response(status_code=204)

        if body_type == "plan_mode_change":
            harness = _session_harness_name(conversation_id)
            if harness == "codex-native":
                enabled = body.get("enabled") if isinstance(body, dict) else None
                if not isinstance(enabled, bool):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'enabled' must be a boolean",
                        },
                    )
                return await _handle_codex_native_plan_mode_change(
                    conversation_id,
                    enabled=enabled,
                )
            return Response(status_code=204)

        if body_type == "permission_mode_change":
            harness = _session_harness_name(conversation_id)
            if harness in ("claude-native", "devin-native"):
                mode = body.get("permission_mode") if isinstance(body, dict) else None
                if mode is not None and not isinstance(mode, str):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'permission_mode' must be a string or null",
                        },
                    )
                if harness == "devin-native":
                    return await _handle_devin_native_permission_mode_change(
                        conversation_id,
                        mode,
                    )
                return await _handle_claude_native_permission_mode_change(
                    conversation_id,
                    mode,
                    body.get("extended_tui_timeout") is True,
                )
            return Response(status_code=204)

        if body_type == "btw_dismiss":
            harness = _session_harness_name(conversation_id)
            if harness == "claude-native":
                return await _handle_claude_native_btw_dismiss(conversation_id)
            return Response(status_code=204)

        if body_type == "run_in_background":
            if _session_harness_name(conversation_id) == "claude-native":
                return await _handle_claude_native_run_in_background(conversation_id)
            return Response(status_code=204)

        if body_type == "codex_approval_mode_change":
            harness = _session_harness_name(conversation_id)
            if harness == "codex-native":
                mode = body.get("approval_mode") if isinstance(body, dict) else None
                if not isinstance(mode, str) or not mode:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'approval_mode' must be a non-empty string",
                        },
                    )
                return await _handle_codex_native_approval_mode_change(
                    conversation_id,
                    mode,
                )
            return Response(status_code=204)

        codex_goal_response = await codex_goal_runner.handle_event(
            conversation_id,
            body_type,
            body,
            session_harness_name=_session_harness_name,
        )
        if codex_goal_response is not None:
            return codex_goal_response

        if body_type == "compact":
            return await _compact_session(conversation_id)

        if body_type == "clear":
            await _cancel_session_compaction(conversation_id)
            if _session_harness_name(conversation_id) == "claude-native":
                return await _handle_claude_native_clear(conversation_id)
            if _session_harness_name(conversation_id) == "codex-native":
                return await _handle_codex_native_clear(conversation_id)
            if _session_harness_name(conversation_id) == "opencode-native":
                return await _handle_opencode_native_clear(conversation_id)
            # Only a server that continues the work in a new session marks the
            # request; an older server's plain clear keeps the unsupported 204.
            if (
                _session_harness_name(conversation_id) == "claude-sdk"
                and isinstance(body, dict)
                and body.get("continue_in_new_session") is True
            ):
                return await _handle_claude_sdk_clear(conversation_id)
            return Response(status_code=204)

        if body_type == "cost_approval_popup":
            elicitation_id = body.get("elicitation_id") if isinstance(body, dict) else None
            message = body.get("message") if isinstance(body, dict) else None
            policy_name = body.get("policy_name") if isinstance(body, dict) else None
            if not isinstance(elicitation_id, str) or not elicitation_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": "Body 'elicitation_id' must be a non-empty string",
                    },
                )
            popup_message = (
                message if isinstance(message, str) and message else "Approval required"
            )
            popup_policy_name = (
                policy_name if isinstance(policy_name, str) and policy_name else None
            )
            harness = _session_harness_name(conversation_id)
            if harness == "claude-native":
                return await _handle_claude_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            if harness == "codex-native":
                return await _handle_codex_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            if harness == "opencode-native":
                return await _handle_opencode_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            return Response(status_code=204)

        if body_type == "policy_blocked_notice":
            if _session_harness_name(conversation_id) == "opencode-native":
                message = body.get("message") if isinstance(body, dict) else None
                policy_name = body.get("policy_name") if isinstance(body, dict) else None
                return await _handle_opencode_native_blocked_notice(
                    conversation_id,
                    message if isinstance(message, str) and message else "Blocked by policy.",
                    policy_name if isinstance(policy_name, str) and policy_name else None,
                )
            return Response(status_code=204)

        if body_type == "approval":
            _data = body.get("data") or body
            await _resolve_runner_approval(
                conversation_id,
                _data.get("elicitation_id", ""),
                _data.get("action", ""),
                _data.get("content"),
                body.get("resolved_by") if "data" in body else None,
            )
            body = {**_data, "type": "approval"}

        try:
            harness_client = await process_manager.get_client(conversation_id, "any")
        except NoLiveHarnessError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "no_live_harness",
                    "detail": "no harness subprocess is running for this conversation",
                },
            )
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "no_harness",
                    "detail": _client_safe_error_detail(exc, context="harness lookup"),
                },
            )
        try:
            resp = await harness_client.post(
                f"/v1/sessions/{conversation_id}/events",
                json=body,
                timeout=30.0,
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={
                    "error": "harness_forward_failed",
                    "detail": _client_safe_error_detail(exc, context="harness event forward"),
                    "event_type": body_type,
                },
            )
        return _forward_harness_response(resp)

    async def _ensure_session_registered(session_id: str) -> None:
        if session_id in _session_start_cache:
            return
        snapshot = await _session_snapshot(session_id)
        _session_start_cache[session_id] = snapshot.created_at
        # Replay discoveries an earlier runner recorded but the server never acknowledged.
        pr_reports.notify(session_id)
        # Only memoize a workspace the server actually returned; a failed
        # fetch is re-resolved lazily by _session_workspace_value.
        if snapshot.ok:
            _session_workspace_cache[session_id] = snapshot.workspace

    async def _resolve_session_spec_entry(session_id: str) -> _SpecEntry | None:
        if (cached_entry := _gated_session_spec_entry(session_id)) is not None:
            return cached_entry
        if spec_resolver is None:
            _session_spec_cache[session_id] = None
            _session_spec_start_harness.pop(session_id, None)
            _session_spec_sub_agent.pop(session_id, None)
            return None
        lock = _session_spec_locks.setdefault(session_id, asyncio.Lock())
        generation = _session_cache_generation(session_id)
        async with lock:
            if (cached_entry := _gated_session_spec_entry(session_id)) is not None:
                return cached_entry
            snapshot = await _session_snapshot(session_id)
            if not snapshot.ok:
                raise OmnigentError(
                    f"session spec resolver: GET /v1/sessions/{session_id} "
                    f"failed with HTTP {snapshot.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            agent_id = snapshot.agent_id
            if not agent_id:
                raise OmnigentError(
                    f"session spec resolver: session {session_id!r} has no agent_id",
                    code=ErrorCode.NOT_FOUND,
                )
            spec_entry = await spec_resolver(agent_id, session_id)
            if spec_entry is None:
                # The session still references agent_id, but its stored bundle
                # no longer resolves (deleted or rebound out from under the
                # live session). A session-lifecycle condition, not a generic
                # NOT_FOUND: the distinct code lets the terminal-ensure and
                # turn-dispatch paths surface a lifecycle reason instead of a
                # runner startup fault.
                raise OmnigentError(
                    f"session spec resolver: agent {agent_id!r} for "
                    f"session {session_id!r} was not found",
                    code=ErrorCode.SESSION_AGENT_MISSING,
                )
            sub_agent_name = snapshot.sub_agent_name
            # Root the child at its own bundle dir. Always wrapped, so an
            # unresolvable workdir registers nothing rather than falling back
            # to the parent's bundle root.
            if sub_agent_name:
                _session_sub_agent_names[session_id] = sub_agent_name
                if _unwrap_resolved_spec(spec_entry) is not None:
                    sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                        spec_entry, sub_agent_name
                    )
                    if sub_entry is None:
                        await _reject_unresolved_sub_agent(
                            session_id, sub_agent_name, spec_entry, generation=generation
                        )
                        _session_sub_agent_resolved[session_id] = False
                    else:
                        spec_entry = sub_entry
                        _session_sub_agent_resolved[session_id] = True
            spec = _unwrap_resolved_spec(spec_entry)
            harness: str | None = None
            if spec is not None:
                harness = cast(str, _session_harness_name(session_id, spec=spec))
                spec = await _apply_agent_start_gate(spec, harness)
                spec_entry = _rewrap_like(spec_entry, spec, _resolved_spec_workdir(spec_entry))
            if _session_cache_generation_is_current(session_id, generation):
                _session_spec_cache[session_id] = spec_entry
                _session_spec_sub_agent[session_id] = (spec_entry, sub_agent_name or None)
                if harness is not None:
                    _session_spec_start_harness[session_id] = (spec_entry, harness)
            return spec_entry

    async def _resolve_session_agent_spec(session_id: str) -> AgentSpec | None:
        entry = await _resolve_session_spec_entry(session_id)
        return _unwrap_spec_entry(entry)

    async def _terminal_model_access(session_id: str, cwd: Path) -> ClaudeModelAccess | None:
        from omnigent.harness_aliases import is_claude_sdk_harness_name
        from omnigent.runtime.workflow import claude_terminal_model_access

        entry = await _resolve_session_spec_entry(session_id)
        spec = _unwrap_spec_entry(entry)
        if spec is None:
            snapshot = await _session_snapshot(session_id)
            if not snapshot.ok or is_claude_sdk_harness_name(_session_harness_name(session_id)):
                raise RuntimeError("Claude SDK terminals require a resolved session spec")
            return None
        return await asyncio.to_thread(
            claude_terminal_model_access,
            spec,
            bundle_dir=_resolved_spec_workdir(entry),
            effective_harness=_session_harness_name(session_id),
            cwd=cwd,
        )

    if terminal_registry is not None:
        terminal_registry.model_access_resolver = _terminal_model_access

    async def _resolve_session_agent_spec_or_none(session_id: str) -> AgentSpec | None:
        """Resolve the session agent spec, tolerating resolution failure.

        The cursor/opencode/kimi launch arms swallow ``OmnigentError`` and
        continue without a spec; this is their spec resolver for
        ``_launch_native_terminal``. An undeclared sub-agent still fails, so
        its terminal never starts as some other agent.
        """
        try:
            return await _resolve_session_agent_spec(session_id)
        except OmnigentError as exc:
            if exc.code == ErrorCode.SUB_AGENT_UNRESOLVED or isinstance(
                exc, _SubAgentMetadataUnavailableError
            ):
                raise
            return None

    async def _resolve_session_skills(session_id: str) -> list[SkillSpec]:
        workflows_enabled, session_triggers_enabled = await server_orchestrator_skills_enabled(
            server_client
        )
        session_skills = latest_session_skills(session_id)
        # Skills are only as current as the spec they came from.
        _session_spec_cache.drop_if_stale(session_id)
        cached = _session_skills_cache.get(session_id)
        if cached is not None:
            (
                expires_at,
                cached_skills,
                cached_workflows_enabled,
                cached_triggers_enabled,
                cached_session_skills,
            ) = cached
            if (
                time.monotonic() < expires_at
                and cached_workflows_enabled == workflows_enabled
                and cached_triggers_enabled == session_triggers_enabled
                and cached_session_skills == session_skills
            ):
                return cached_skills
        entry = await _resolve_session_spec_entry(session_id)
        spec = _unwrap_resolved_spec(entry) if entry is not None else None
        if spec is None:
            return []
        workspace = await _session_workspace_value(session_id)
        candidate_roots = [
            Path(workspace).resolve()
            if workspace is not None
            else (runner_workspace.resolve() if runner_workspace is not None else None),
            _resolved_spec_workdir(entry),
        ]
        roots: list[Path] = []
        for candidate in candidate_roots:
            if candidate is None:
                continue
            resolved = candidate.resolve()
            if resolved not in roots:
                roots.append(resolved)
        if not roots:
            roots.append(Path.cwd())

        skills = await asyncio.to_thread(
            resolve_session_skills,
            spec,
            tuple(roots),
            _resolved_spec_workdir(entry),
            workflows_enabled=workflows_enabled,
            session_triggers_enabled=session_triggers_enabled,
            session_skills=session_skills,
        )
        # The spec may have been evicted while skills were scanned; don't
        # cache skills for a spec the session no longer uses.
        if _session_spec_cache.get(session_id) is not entry:
            return skills
        _session_skills_cache[session_id] = (
            time.monotonic() + _SESSION_SKILLS_CACHE_TTL_SECONDS,
            skills,
            workflows_enabled,
            session_triggers_enabled,
            session_skills,
        )
        return skills

    _resource_routes = register_resource_routes(
        app,
        _antigravity_terminal_ensure_locks=_antigravity_terminal_ensure_locks,
        _claude_terminal_ensure_locks=_claude_terminal_ensure_locks,
        _codex_terminal_ensure_locks=_codex_terminal_ensure_locks,
        _cursor_terminal_ensure_locks=_cursor_terminal_ensure_locks,
        _devin_terminal_ensure_locks=_devin_terminal_ensure_locks,
        _discard_comment_relay=_discard_comment_relay,
        _ensure_comment_relay_started=_ensure_comment_relay_started,
        _ensure_session_registered=_ensure_session_registered,
        _goose_terminal_ensure_locks=_goose_terminal_ensure_locks,
        _hermes_terminal_ensure_locks=_hermes_terminal_ensure_locks,
        _kimi_terminal_ensure_locks=_kimi_terminal_ensure_locks,
        _kiro_terminal_ensure_locks=_kiro_terminal_ensure_locks,
        _native_pane_names=_native_pane_names,
        _opencode_terminal_ensure_locks=_opencode_terminal_ensure_locks,
        _pi_terminal_ensure_locks=_pi_terminal_ensure_locks,
        _publish_event=_publish_event,
        _qwen_terminal_ensure_locks=_qwen_terminal_ensure_locks,
        _rebind_claude_bridge=_rebind_claude_bridge,
        _record_session_claude_launch_config=_record_session_claude_launch_config,
        _repl_terminal_ensure_locks=_repl_terminal_ensure_locks,
        _repop_pending_cost_popup_on_attach=_repop_pending_cost_popup_on_attach,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_agent_spec_or_none=_resolve_session_agent_spec_or_none,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _resolve_session_fs_registry=_resolve_session_fs_registry,
        _resolve_session_spec_entry=_resolve_session_spec_entry,
        _resp_to_conv=_resp_to_conv,
        _search_registry_for_root=_search_registry_for_root,
        _session_comment_relays=_session_comment_relays,
        auth_token_factory=auth_token_factory,
        filesystem_registry=filesystem_registry,
        resource_registry=resource_registry,
        server_client=server_client,
        terminal_registry=terminal_registry,
    )
    register_chrome_browser_routes(app)
    _ensure_native_terminal_for_turn = _resource_routes.ensure_native_terminal_for_turn
    _require_os_env = _resource_routes.require_os_env
    _resolve_conversation_id = _resource_routes.resolve_conversation_id

    async def _release_session_harness(session_id: str) -> None:
        if process_manager is not None:
            await process_manager.release(session_id)

    _native_controls = build_native_controls(
        _active_turns=_active_turns,
        _background_tasks=_background_tasks,
        _begin_turn_slot=_begin_turn_slot,
        _claude_model_options_rows=_claude_model_options_rows,
        _codex_native_bridge_state_for_session=_codex_native_bridge_state_for_session,
        _codex_native_bridge_state_and_dir_for_session=(
            _codex_native_bridge_state_and_dir_for_session
        ),
        _codex_terminal_ensure_locks=_codex_terminal_ensure_locks,
        _ensure_comment_relay_started=_ensure_comment_relay_started,
        _ensure_native_terminal_for_turn=_ensure_native_terminal_for_turn,
        _fetch_session_model_override=_fetch_session_model_override,
        _ingest_cond=_ingest_cond,
        _ingest_next_seq=_ingest_next_seq,
        _ingest_now_serving=_ingest_now_serving,
        _load_history_as_input=_load_history_as_input,
        _model_dialog_watchers=_model_dialog_watchers,
        _native_cost_popup_config_file=_native_cost_popup_config_file,
        _native_pane_status=_native_pane_status,
        _opencode_terminal_ensure_locks=_opencode_terminal_ensure_locks,
        _publish_event=_publish_event,
        _publish_turn_status=_publish_turn_status,
        _release_session_harness=_release_session_harness,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _run_turn_bg=_run_turn_bg,
        _sdk_compact_inprogress=_sdk_compact_inprogress,
        _session_cursor_model_names=_session_cursor_model_names,
        _session_harness_name=_session_harness_name,
        _session_histories=_session_histories,
        _session_message_buffers=_session_message_buffers,
        _session_reasoning_effort=_session_reasoning_effort,
        _session_spec_cache=_session_spec_cache,
        resource_registry=resource_registry,
        server_client=server_client,
    )
    _codex_native_model_options = _native_controls.codex_native_model_options
    _handle_claude_native_btw_dismiss = _native_controls.handle_claude_native_btw_dismiss
    _handle_claude_native_run_in_background = (
        _native_controls.handle_claude_native_run_in_background
    )
    _handle_claude_native_clear = _native_controls.handle_claude_native_clear
    _handle_claude_native_compact = _native_controls.handle_claude_native_compact
    _handle_claude_native_cost_popup = _native_controls.handle_claude_native_cost_popup
    _handle_claude_native_effort_change = _native_controls.handle_claude_native_effort_change
    _handle_claude_native_model_change = _native_controls.handle_claude_native_model_change
    _handle_claude_native_permission_mode_change = (
        _native_controls.handle_claude_native_permission_mode_change
    )
    _handle_claude_sdk_clear = _native_controls.handle_claude_sdk_clear
    _handle_claude_sdk_compact = _native_controls.handle_claude_sdk_compact
    _handle_codex_native_approval_mode_change = (
        _native_controls.handle_codex_native_approval_mode_change
    )
    _handle_codex_native_clear = _native_controls.handle_codex_native_clear
    _handle_codex_native_compact = _native_controls.handle_codex_native_compact
    _handle_codex_native_cost_popup = _native_controls.handle_codex_native_cost_popup
    _handle_codex_native_plan_mode_change = _native_controls.handle_codex_native_plan_mode_change
    _handle_codex_native_settings_update = _native_controls.handle_codex_native_settings_update
    _handle_cursor_native_compact = _native_controls.handle_cursor_native_compact
    _handle_cursor_native_model_change = _native_controls.handle_cursor_native_model_change
    _handle_devin_native_compact = _native_controls.handle_devin_native_compact
    _handle_devin_native_effort_change = _native_controls.handle_devin_native_effort_change
    _handle_devin_native_model_change = _native_controls.handle_devin_native_model_change
    _handle_devin_native_permission_mode_change = (
        _native_controls.handle_devin_native_permission_mode_change
    )
    _handle_hermes_native_compact = _native_controls.handle_hermes_native_compact
    _handle_kiro_native_model_change = _native_controls.handle_kiro_native_model_change
    _handle_opencode_native_blocked_notice = _native_controls.handle_opencode_native_blocked_notice
    _handle_opencode_native_clear = _native_controls.handle_opencode_native_clear
    _handle_opencode_native_compact = _native_controls.handle_opencode_native_compact
    _handle_opencode_native_cost_popup = _native_controls.handle_opencode_native_cost_popup
    _handle_opencode_native_model_change = _native_controls.handle_opencode_native_model_change
    _handle_pi_native_compact = _native_controls.handle_pi_native_compact
    _handle_pi_native_effort_change = _native_controls.handle_pi_native_effort_change
    _handle_pi_native_model_change = _native_controls.handle_pi_native_model_change
    _handle_qwen_native_compact = _native_controls.handle_qwen_native_compact
    _is_sdk_compact_body = _native_controls.is_sdk_compact_body
    _opencode_native_model_options = _native_controls.opencode_native_model_options
    _teardown_session_terminals = _native_controls.teardown_session_terminals

    _compact_handlers: dict[str, Callable[[str], Coroutine[Any, Any, Response]]] = {
        "claude-native": _handle_claude_native_compact,
        "codex-native": _handle_codex_native_compact,
        "opencode-native": _handle_opencode_native_compact,
        "cursor-native": _handle_cursor_native_compact,
        "pi-native": _handle_pi_native_compact,
        "hermes-native": _handle_hermes_native_compact,
        "qwen-native": _handle_qwen_native_compact,
        "devin-native": _handle_devin_native_compact,
        "claude-sdk": _handle_claude_sdk_compact,
    }

    async def _compact_session(session_id: str) -> Response:
        handler = _compact_handlers.get(_session_harness_name(session_id) or "")
        return await handler(session_id) if handler is not None else Response(status_code=204)

    def _compaction_is_busy(session_id: str) -> bool:
        if session_id in _active_turns or _session_message_buffers.get(session_id):
            return True
        if is_native_harness(_session_harness_name(session_id)):
            # Wait for both the pane and the runner to confirm settlement.
            return (
                _native_pane_status.get(session_id) not in {"idle", "failed"}
                or resource_registry.session_turn_is_active(session_id)
                or resource_registry.session_has_background_agents(session_id)
            )
        return False

    def _compaction_request_failed(session_id: str, failure: Response | Exception) -> None:
        _logger.warning(
            "Queued compaction failed for session=%s: %s",
            session_id,
            failure.status_code if isinstance(failure, Response) else type(failure).__name__,
            extra={"session_id": session_id},
        )
        # These controls publish their own failure for the exceptions they
        # catch; anything else still needs the generic event.
        harness = _session_harness_name(session_id)
        if (isinstance(failure, Response) and harness in {"cursor-native", "qwen-native"}) or (
            isinstance(failure, Exception) and harness == "claude-sdk"
        ):
            return
        _publish_event(session_id, {"type": "response.compaction.failed"})

    async def _compact_session_when_settled(session_id: str) -> None:
        """Run a pending compaction control once the turn and the ingest gate settle.

        Withdrawing the request ends the wait, so this task is never cancelled.
        """
        while session_id in _session_compact_pending and not _shutting_down.is_set():
            if (
                session_id in _compaction_stopped_turns
                or _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(session_id, 0)
                or _compaction_is_busy(session_id)
            ):
                await asyncio.sleep(_SESSION_COMPACT_POLL_INTERVAL_S)
                continue
            # No await from these checks to the control's first step, so the
            # gate is still quiet.
            _session_compact_pending.discard(session_id)
            _session_compact_dispatching[session_id] = cast(
                "asyncio.Task[None]", asyncio.current_task()
            )
            # The claude-sdk control takes its own ingest ticket; native
            # controls type under this one.
            holds_gate = _session_harness_name(session_id) != "claude-sdk"
            seq = _ingest_next_seq.get(session_id, 0)
            cond = _ingest_cond.setdefault(session_id, asyncio.Condition())
            if holds_gate:
                _ingest_next_seq[session_id] = seq + 1
            try:
                response = await _compact_session(session_id)
                if response.status_code != 200:
                    _compaction_request_failed(session_id, response)
            except Exception as error:  # noqa: BLE001 - report deferred control failures.
                _compaction_request_failed(session_id, error)
            finally:
                _session_compact_dispatching.pop(session_id, None)
                if holds_gate:
                    async with cond:
                        if _ingest_cond.get(session_id) is cond:
                            _ingest_now_serving[session_id] = seq + 1
                            cond.notify_all()
            return

    def _resume_native_compaction_if_settled(session_id: str) -> None:
        if (
            session_id in _compaction_stopped_turns
            and session_id not in _compaction_controls_inflight
            and is_native_harness(_session_harness_name(session_id))
            and not _compaction_is_busy(session_id)
        ):
            _compaction_stopped_turns.discard(session_id)

    @contextlib.contextmanager
    def _interrupting_compaction(session_id: str) -> Iterator[None]:
        _compaction_stopped_turns.add(session_id)
        _compaction_controls_inflight[session_id] = (
            _compaction_controls_inflight.get(session_id, 0) + 1
        )
        try:
            yield
        finally:
            remaining = _compaction_controls_inflight[session_id] - 1
            if remaining:
                _compaction_controls_inflight[session_id] = remaining
            else:
                _compaction_controls_inflight.pop(session_id)
            _resume_native_compaction_if_settled(session_id)

    def _invalidate_compaction_origin(session_id: str) -> None:
        # Keep cancellation generations across teardown so late operations stay stale.
        _compaction_cancel_epochs[session_id] = _compaction_cancel_epochs.get(session_id, 0) + 1

    async def _cancel_session_compaction(session_id: str) -> None:
        """Withdraw a pending request and wait out a control being dispatched."""
        _invalidate_compaction_origin(session_id)
        _session_compact_pending.discard(session_id)
        dispatching = _session_compact_dispatching.get(session_id)
        if dispatching is not None and dispatching is not asyncio.current_task():
            # Shielded so a cancelled caller cannot abandon a control mid-flight.
            await asyncio.shield(dispatching)

    async def _withdraw_session_compactions() -> None:
        """Withdraw every pending request and wait out dispatching controls."""
        _session_compact_pending.clear()
        dispatching = [
            asyncio.shield(task)
            for task in _session_compact_dispatching.values()
            if not task.done()
        ]
        if dispatching:
            await asyncio.wait(dispatching, timeout=_SESSION_COMPACT_WITHDRAW_TIMEOUT_S)

    def _compaction_origin_guard(
        session_id: str, owns_turn: Callable[[], bool] | None = None
    ) -> Callable[[], bool]:
        _resume_native_compaction_if_settled(session_id)
        if session_id in _compaction_stopped_turns:
            return lambda: False
        epoch = _compaction_cancel_epochs.get(session_id, 0)
        return lambda: (
            _compaction_cancel_epochs.get(session_id, 0) == epoch
            and (owns_turn is None or owns_turn())
            and session_id not in _compaction_stopped_turns
        )

    def _request_session_compaction(session_id: str) -> _JsonObject:
        if _shutting_down.is_set():
            return {"session_id": session_id, "error": "Runner is shutting down."}
        _resume_native_compaction_if_settled(session_id)
        if session_id in _compaction_stopped_turns:
            return {"session_id": session_id, "error": "The current turn is being interrupted."}
        if _session_harness_name(session_id) not in _compact_handlers:
            return {
                "session_id": session_id,
                "error": "Compaction is unavailable for this harness.",
            }
        if is_native_harness(_session_harness_name(session_id)):
            # A calling tool proves the turn is active even if its start edge is delayed.
            _record_native_pane_status(session_id, "running")
            resource_registry.note_external_session_status(session_id, "running")
        already_queued = (
            session_id in _session_compact_pending or session_id in _session_compact_dispatching
        )
        if not already_queued:
            _session_compact_pending.add(session_id)
            settle = asyncio.create_task(
                _compact_session_when_settled(session_id),
                name=f"session-compact-{session_id}",
            )
            settle.add_done_callback(_background_tasks.discard)
            _background_tasks.add(settle)
        return {
            "session_id": session_id,
            "status": "queued",
            "already_queued": already_queued,
            "message": "Compaction runs after this turn ends. Finish the current turn now.",
        }

    app.state.request_session_compaction = _request_session_compaction
    app.state.withdraw_session_compactions = _withdraw_session_compactions

    @contextlib.asynccontextmanager
    async def _admit_live_mcp_input(session_id: str) -> AsyncIterator[bool]:
        seq = _ingest_next_seq.get(session_id, 0)
        if (
            seq != _ingest_now_serving.get(session_id, 0)
            or session_id in _active_turns
            or _session_message_buffers.get(session_id)
        ):
            yield False
            return
        cond = _ingest_cond.setdefault(session_id, asyncio.Condition())
        _ingest_next_seq[session_id] = seq + 1

        async def release() -> None:
            async with cond:
                if _ingest_cond.get(session_id) is cond:
                    _ingest_now_serving[session_id] = seq + 1
                    cond.notify_all()

        try:
            yield True
        finally:
            await await_joined(release())

    register_live_mcp_routes(
        app,
        process_manager=process_manager,
        claude_native=ClaudeNativeMcpControls(
            session_harness_name=_session_harness_name,
            native_pane_status=_native_pane_status,
            resource_registry=resource_registry,
            server_client=server_client,
            admit_input=_admit_live_mcp_input,
        ),
    )
    register_model_option_routes(
        app,
        _claude_model_options_rows=_claude_model_options_rows,
        _codex_native_model_options=_codex_native_model_options,
        _opencode_native_model_options=_opencode_native_model_options,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _resolve_session_skills=_resolve_session_skills,
        _session_cursor_model_names=_session_cursor_model_names,
        _session_harness_name=_session_harness_name,
        _session_spec_cache=_session_spec_cache,
        server_client=server_client,
    )

    @app.post("/v1/sessions/{session_id}/resources/environments/{environment_id}/shell")
    async def run_environment_shell(
        session_id: str,
        environment_id: str,
        request: Request,
    ) -> JSONResponse:
        from omnigent.runner.environment_filesystem import (
            _run_os_env_async,
        )

        agent_spec = await _require_os_env(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )
        body = await request.json()
        command = body.get("command")
        if not command or not isinstance(command, str):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'command' is required",
                    }
                },
            )
        timeout = body.get("timeout")
        if timeout is not None and not isinstance(timeout, int):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'timeout' must be an integer",
                    }
                },
            )
        result = await _run_os_env_async(
            env.shell,
            command,
            timeout,
        )
        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.shell_result",
                "stdout": result["stdout"],
                "stderr": result["stderr"],
                "exit_code": result["exit_code"],
                "timed_out": result["timed_out"],
                "cwd": result.get("cwd"),
            },
        )

    @app.get("/v1/sessions/{session_id}/resources/{resource_id}")
    async def get_session_resource(
        session_id: str,
        resource_id: str,
    ) -> JSONResponse:
        resource = resource_registry.get_resource(
            session_id,
            resource_id,
        )
        if resource is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": (f"Resource {resource_id!r} not found"),
                    }
                },
            )
        return JSONResponse(
            status_code=200,
            content=session_resource_view_to_dict(resource),
        )

    def _clear_session_agent_caches(session_id: str) -> None:
        _session_spec_cache.pop(session_id, None)
        _session_sub_agent_refusals.pop(session_id, None)
        _session_spec_start_harness.pop(session_id, None)
        _session_spec_sub_agent.pop(session_id, None)
        _session_root_spec_cache.pop(session_id, None)
        _session_agent_ids.pop(session_id, None)
        _session_agent_revisions.pop(session_id, None)
        _session_harness_overrides.pop(session_id, None)
        # Bump so any in-flight fill discards its write rather than reinstating it.
        _session_cache_generations[session_id] = _session_cache_generations.get(session_id, 0) + 1
        _session_snapshot_cache.pop(session_id, None)
        _session_skills_cache.pop(session_id, None)
        _session_cursor_model_names.pop(session_id, None)
        _drop_session_claude_launch_config(session_id)
        _session_tool_schemas.pop(session_id, None)
        _session_tool_schemas_routing.pop(session_id, None)
        _session_mcp_spec_hash.pop(session_id, None)
        _instruction_delivery_warned.pop(session_id, None)
        _session_sub_agent_resolved.pop(session_id, None)

    async def _invalidate_session_agent_state(session_id: str) -> None:
        """Clear all agent-derived caches and release the harness subprocess.

        Both dispatch paths (background ``_run_turn_bg_setup_and_stream`` and
        direct-stream ``_stream_message_to_harness``) call this shared routine
        on an in-conversation agent switch, so the eviction scope cannot
        diverge between the two paths.
        """
        _clear_session_agent_caches(session_id)
        if process_manager is not None:
            await process_manager.release(session_id)

    async def _sync_session_agent(
        session_id: str, agent_id: str | None, revision: str | None
    ) -> None:
        """Reset agent-derived state when a turn's agent or its effective revision changed.

        The server stamps ``agent_revision`` on each turn, so a reinstall or an
        edit made through any server replica reaches this session's next turn. A
        spec cached by a turn without a revision is rebuilt when one arrives.
        """
        prior_id = _session_agent_ids.get(session_id)
        prior_revision = _session_agent_revisions.get(session_id)
        if agent_id and prior_id is not None and prior_id != agent_id:
            _logger.info(
                "agent switch detected for %s: %s -> %s; resetting session caches",
                session_id,
                prior_id,
                agent_id,
                extra={"session_id": session_id},
            )
            await _invalidate_session_agent_state(session_id)
        elif (
            revision
            and revision != prior_revision
            and (
                prior_revision is not None
                or session_id in _session_spec_cache
                or session_id in _session_root_spec_cache
                or (
                    session_id in _session_sub_agent_refusals
                    and _session_sub_agent_refusals[session_id].agent_revision != revision
                )
            )
        ):
            _logger.info(
                "agent %s changed for %s; resetting session caches",
                agent_id,
                session_id,
                extra={"session_id": session_id},
            )
            # Same agent, new bundle: rebuild the spec like an MCP edit does,
            # keeping the harness process and the harness the server pinned.
            override = _session_harness_overrides.get(session_id)
            _clear_session_agent_caches(session_id)
            if override is not None:
                _session_harness_overrides[session_id] = override
        if agent_id:
            _session_agent_ids[session_id] = agent_id
        if revision:
            _session_agent_revisions[session_id] = revision

    @app.delete("/v1/sessions/{session_id}/resources")
    async def cleanup_session_resources(
        session_id: str,
    ) -> JSONResponse:
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        if process_manager is not None:
            await process_manager.release(session_id)
        await resource_registry.cleanup_session(session_id)
        _disarm_native_completion(session_id)
        await _delete_native_bridge_dirs(
            server_client=server_client,
            session_id=session_id,
        )
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.resources.cleaned",
                "cleaned": True,
            },
        )

    @app.post("/v1/sessions/{session_id}/reset-state")
    async def reset_session_state(session_id: str) -> JSONResponse:
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        await _teardown_session_terminals(session_id)
        if process_manager is not None:
            await process_manager.release(session_id)
        await resource_registry.cleanup_session(session_id)
        _clear_session_agent_caches(session_id)
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.state_reset",
                "reset": True,
            },
        )

    @app.post("/v1/sessions/{session_id}/agent-cache/reset")
    async def reset_session_agent_cache(session_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        agent_id = body.get("agent_id") if isinstance(body, dict) else None
        if not isinstance(agent_id, str) or not agent_id:
            agent_id = _session_agent_ids.get(session_id)
        if not agent_id:
            with contextlib.suppress(OmnigentError, httpx.HTTPError, RuntimeError):
                snapshot = await _session_snapshot(session_id)
                if snapshot.ok and snapshot.agent_id:
                    agent_id = snapshot.agent_id

        _clear_session_agent_caches(session_id)
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "agent_id": agent_id,
                "object": "session.agent_cache_reset",
                "reset": True,
            },
        )

    def _memory_dispatch_spec(
        session_id: str, entry: _SpecEntry | None, spec: AgentSpec
    ) -> AgentSpec:
        binding = _session_comment_relays.get(session_id)
        if binding is None or binding.spec_entry is not entry:
            return spec
        from omnigent.memory_availability import with_authored_memory_tools, without_memory_tools

        if binding.memory_suppressed:
            return without_memory_tools(spec)
        if spec.memory_opted_out and spec.memory_preference_available:
            return with_authored_memory_tools(spec)
        return spec

    register_mcp_routes(
        app,
        _publish_event=_publish_event,
        _recover_undrained_subagent_results=_recover_undrained_subagent_results,
        _resolve_conversation_id=_resolve_conversation_id,
        _resolve_session_agent_spec_or_none=_resolve_session_agent_spec_or_none,
        _resolve_session_spec_entry=_resolve_session_spec_entry,
        _session_agent_ids=_session_agent_ids,
        _session_async_tasks=_session_async_tasks,
        _session_harness_name=_session_harness_name,
        _session_inboxes=_session_inboxes,
        _session_runtime_cwd=_session_runtime_cwd,
        _session_explicit_workspace=_session_explicit_workspace,
        _session_spec_cache=_session_spec_cache,
        filesystem_registry=filesystem_registry,
        mcp_execution_registry=mcp_execution_registry,
        mcp_manager=mcp_manager,
        process_manager=process_manager,
        resource_registry=resource_registry,
        runner_workspace=runner_workspace,
        server_client=server_client,
        spec_resolver=spec_resolver,
        terminal_registry=terminal_registry,
        wake_on_async_result=_wake_on_async_result,
        request_compaction=_request_session_compaction,
        memory_dispatch_spec=_memory_dispatch_spec,
    )

    async def _catch_up_scan() -> None:
        global _server_accepts_inferred_status, _server_accepts_input_only_failures
        invalidate_server_features(server_client)
        # A server that restarted with ``chrome_browser`` off stops the host-Chrome tab watches.
        from omnigent.runner.chrome_browser_agent_routing import (
            refresh_host_chrome_after_reconnect,
        )

        try:
            await refresh_host_chrome_after_reconnect(server_client)
        except Exception:
            _logger.warning("Host Chrome refresh after reconnect failed", exc_info=True)
        # The new connection may reach an older server; it must accept inferred status
        # and input-only failures anew.
        _server_accepts_inferred_status = False
        _server_accepts_input_only_failures = False
        recreated_prompts = pending_approvals.notify_server_reconnect()
        if recreated_prompts:
            _logger.info(
                "Recreating %d pending approval or elicitation request(s) after reconnect",
                recreated_prompts,
                extra={"session_id": runner_primary_session_id()},
            )
        # The tunnel just reconnected, which usually means the SERVER restarted
        # (deploy, crash, replica failover) and lost its in-memory session-status
        # cache. This runner did not restart, so every status source still
        # believes its last edge was delivered and nothing re-asserts — a
        # native session mid-turn during the restart would sit on a stale
        # ``idle`` for the rest of the turn. Re-arm them before the item scan
        # below (which skips native harnesses entirely).
        # A server that rejected the background flag may have been upgraded.
        background_reports.resume()
        # A restarted server lost the ACP model lists it was sent.
        forget_acp_model_options()
        if resource_registry is not None:
            try:
                resource_registry.resync_session_statuses()
            except Exception:
                _logger.warning(
                    "Session status resync failed after reconnect",
                    exc_info=True,
                    extra={"session_id": runner_primary_session_id()},
                )
        # A server outage at child-completion time fails the wake POST past its
        # bounded retries; the server is reachable again now, so re-deliver
        # those stranded wakes or the parent never learns its child finished.
        _retry_stranded_wakes()
        for session_id in list(_session_histories):
            if _is_native_harness(session_id):
                continue
            try:
                after_id = _last_server_item_id.get(session_id)
                all_new: list[_JsonObject] = []
                while True:
                    params: dict[str, str] = {
                        "limit": "100",
                        "order": "asc",
                    }
                    if after_id:
                        params["after"] = after_id
                    resp = await server_client.get(
                        f"/v1/sessions/{session_id}/items",
                        params=params,
                        timeout=10.0,
                    )
                    if resp.status_code != 200:
                        break
                    page = resp.json()
                    page_items = page.get("data", [])
                    if not page_items:
                        break
                    all_new.extend(page_items)
                    last_id = page_items[-1].get("id")
                    if last_id:
                        after_id = last_id
                        _last_server_item_id[session_id] = last_id
                    if not page.get("has_more", False):
                        break
                if not all_new:
                    continue
                new_items = _convert_raw_items_to_input(all_new)
                _session_histories.setdefault(session_id, []).extend(
                    new_items,
                )
                if (
                    session_id not in _active_turns
                    and new_items
                    and new_items[-1].get("role") == "user"
                ):
                    if (
                        _message_already_taken(
                            session_id, {"persisted_item_id": new_items[-1].get("id")}
                        )
                        is not None
                    ):
                        _logger.info(
                            "catch-up re-run of an input this runner already accepted: "
                            "session_id=%s count=%d",
                            session_id,
                            next(_CATCH_UP_ACCEPTED_RERUNS),
                        )
                    _begin_turn_slot(session_id)
                    _publish_turn_status(session_id, "running")
                    agent_id = _session_agent_ids.get(session_id)
                    msg_body: _JsonObject = {
                        "agent_id": agent_id,
                        "model": agent_id or "",
                        # Catch-up has no live server dispatch carrying renderer state.
                        "browser_renderer_available": False,
                    }
                    _turn_task = asyncio.create_task(
                        _run_turn_bg(msg_body, session_id),
                        name=f"turn-catchup-{session_id}",
                    )
                    _active_turns[session_id] = _turn_task
                    _turn_task.add_done_callback(
                        _background_tasks.discard,
                    )
                    _background_tasks.add(_turn_task)
            except (httpx.HTTPError, RuntimeError):
                _logger.warning(
                    "Catch-up scan failed for %s",
                    session_id,
                    exc_info=True,
                )

    app.state.catch_up_scan = _catch_up_scan

    _pane_reaper_registry = getattr(resource_registry, "terminal_registry", None)
    if (
        resource_registry is not None
        and _pane_reaper_registry is not None
        and hasattr(_pane_reaper_registry, "native_panes")
    ):
        from omnigent.harnesses.claude_native.bridge import approval_wait_is_fresh
        from omnigent.native.native_cost_popup import (
            _tmux_last_client_input_at,
            _tmux_window_activity_at,
        )
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event
        from omnigent.terminals.pane_reaper import (
            BACKGROUND_SHELL_PANE_HOLD_S,
            PANE_OUTPUT_BUSY_WINDOW_S,
            NativePaneReaper,
            PaneRef,
        )

        def _native_panes_for_reaper() -> list[PaneRef]:
            panes: list[PaneRef] = []
            for conv_id, name, socket_path in _pane_reaper_registry.native_panes():
                terminal_id = terminal_resource_id(name, "main")
                if is_native_harness(
                    resource_registry.terminal_resource_role(conv_id, terminal_id)
                ):
                    instance = _pane_reaper_registry.get(conv_id, name, "main")
                    panes.append(
                        PaneRef(
                            conv_id,
                            terminal_id,
                            name,
                            socket_path,
                            instance,
                            sub_agent=_is_sub_agent_session(conv_id),
                        )
                    )
            return panes

        async def _server_confirms_turn_in_flight(conv_id: str) -> bool:
            """Whether the server still records the session's turn as in flight.

            Most native turns report their end to the server, which relays it here.
            When that relay is lost, the runner's record says ``running`` until the
            session is deleted; the server's status settles it.

            :param conv_id: Session/conversation id, e.g. ``"conv_abc123"``.
            :returns: ``False`` when the server reports the session settled, after
                updating the runner's record to match; ``True`` otherwise,
                including when the server cannot be asked.
            """
            epoch = _turn_bind_epoch.get(conv_id)
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{conv_id}", params=_SESSION_METADATA_PARAMS, timeout=10.0
                )
                body = resp.json() if resp.status_code == 200 else None
            except Exception:  # noqa: BLE001 - any failure to ask the server keeps the pane
                return True
            status = body.get("status") if isinstance(body, dict) else None
            if not isinstance(status, str) or status in _IN_FLIGHT_SESSION_STATUSES:
                return True
            # A turn that started while the reply was in flight makes the reply stale.
            if (
                conv_id in _active_turns
                or _turn_bind_epoch.get(conv_id) != epoch
                or _native_pane_status.get(conv_id) != "running"
            ):
                return True
            _logger.info(
                "native pane reaper: server reports %s for conversation %s, whose turn "
                "this runner still recorded as running",
                status,
                conv_id,
                extra={"session_id": conv_id},
            )
            _record_native_pane_status(conv_id, status)
            resource_registry.note_external_session_status(conv_id, status)
            return False

        async def _native_pane_is_busy(pane: PaneRef) -> bool:
            conv_id = pane.conversation_id
            if await _native_pane_busy_without_shell(pane):
                _background_shell_pane_hold_since.pop(conv_id, None)
                return True
            if conv_id not in _sessions_with_background_shell:
                return False
            now = time.monotonic()
            held_since = _background_shell_pane_hold_since.setdefault(conv_id, now)
            return now - held_since < BACKGROUND_SHELL_PANE_HOLD_S

        async def _native_pane_busy_without_shell(pane: PaneRef) -> bool:
            conv_id = pane.conversation_id
            if conv_id in _active_turns or (
                process_manager is not None and process_manager.has_active_turn(conv_id)
            ):
                return True
            # A pane parked on a permission prompt emits nothing and reports no
            # active turn, so every signal above reads idle. Reaping it kills the
            # prompt and strands its approval card unanswerable.
            if approval_wait_is_fresh(conv_id):
                return True
            # A settled turn's background agent still works in this pane.
            if resource_registry.session_has_background_agents(conv_id):
                return True
            # An attached viewer alone does not spare the pane (a tab left open
            # overnight kept idle native stacks resident). Count it only when a
            # human drove it recently: a CLI keypress, or any web-bridge event.
            input_at = await asyncio.to_thread(
                _tmux_last_client_input_at, str(pane.socket_path), "main"
            )
            if input_at is not None and time.time() - input_at < PANE_OUTPUT_BUSY_WINDOW_S:
                return True
            instance = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
            if instance is not None and instance.client_interaction_within(
                PANE_OUTPUT_BUSY_WINDOW_S
            ):
                return True
            # Output is primary evidence, independent of the status pipeline (a
            # stalled forwarder once froze it and got a live session reaped). The
            # watcher's screen diff ignores title updates and identical repaints.
            screen_changed = (
                instance.screen_changed_within(PANE_OUTPUT_BUSY_WINDOW_S)
                if instance is not None
                else None
            )
            if screen_changed is None:
                # No fresh watcher view: tmux stamps window_activity on every byte.
                activity_at = await asyncio.to_thread(
                    _tmux_window_activity_at, str(pane.socket_path), "main"
                )
                screen_changed = (
                    activity_at is not None
                    and time.time() - activity_at < PANE_OUTPUT_BUSY_WINDOW_S
                )
            if screen_changed:
                return True
            if _native_pane_status.get(conv_id) == "running":
                return await _server_confirms_turn_in_flight(conv_id)
            return False

        async def _reap_native_pane(pane: PaneRef) -> None:
            conv_id = pane.conversation_id
            reaped = pane.instance
            if reaped is None:
                reaped = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
            # Launch and ensure paths hold this lock, so a message that re-creates
            # the session waits for the reap, then starts its own pane, forwarder,
            # helper server and relay instead of having them torn down here.
            lock = _native_terminal_ensure_locks[pane.terminal_name].setdefault(
                conv_id, asyncio.Lock()
            )
            async with lock:
                current = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
                if current is not None and current is not reaped:
                    _logger.info(
                        "native pane reaper: pane for conversation %s was replaced after "
                        "it was judged idle; leaving the new one",
                        conv_id,
                        extra={"session_id": conv_id},
                    )
                    return
                # A message can reuse the pane while the reap waits for the lock.
                if await _native_pane_is_busy(pane):
                    _logger.info(
                        "native pane reaper: pane for conversation %s became busy while "
                        "the reap waited; leaving it",
                        conv_id,
                        extra={"session_id": conv_id},
                    )
                    return
                try:
                    await resource_registry.close_terminal(conv_id, pane.terminal_id)
                finally:
                    # The pane's forwarder, helper server and tool relay outlive it
                    # otherwise; ``finally`` so a partially failed close cannot leak them.
                    await _native_runtime.teardown_codex_native_app_server(conv_id)
                    await _cancel_auto_forwarder_task(conv_id)
                    await _native_runtime.teardown_opencode_native_server(conv_id)
                    if binding := _session_comment_relays.get(conv_id):
                        _discard_comment_relay(conv_id, binding.relay)
                    _publish_terminal_deleted_event(
                        conversation_id=conv_id,
                        terminal_name=pane.terminal_name,
                        session_key="main",
                        publish_event=_publish_event,
                    )

        app.state.native_pane_reaper = NativePaneReaper(
            list_native_panes=_native_panes_for_reaper,
            is_busy=_native_pane_is_busy,
            reap=_reap_native_pane,
            idle_timeout_s=native_pane_idle_timeout_s,
        )
    else:
        app.state.native_pane_reaper = None

    return app


def create_runner_app_from_env() -> FastAPI:
    """Lightweight uvicorn ``--factory`` entry point for transport subprocesses.

    Reads ``RUNNER_SERVER_URL`` from the environment and constructs a
    minimal :class:`httpx.AsyncClient` for the Omnigent server, then delegates
    to :func:`create_runner_app` with no :class:`HarnessProcessManager`,
    no spec resolver, and no terminal registry.

    Used as the default ``app_factory_path`` for
    :class:`~omnigent.runner.transports.tcp.RunnerTCPSubprocess` and
    :class:`~omnigent.runner.transports.uds.RunnerSubprocess`.  It is
    intentionally lighter than :func:`omnigent.runner._entry.create_app`
    so transport smoke tests start quickly without spawning harness pools
    or sweeping orphan directories.

    :returns: A :class:`FastAPI` runner app backed by an httpx client
        pointed at ``RUNNER_SERVER_URL``.
    :raises RuntimeError: If ``RUNNER_SERVER_URL`` is not set in the
        environment.
    """
    import os

    import httpx

    server_url = os.environ.get("RUNNER_SERVER_URL", "").strip()
    if not server_url:
        raise RuntimeError("RUNNER_SERVER_URL is required for the runner subprocess factory")
    from omnigent.cli_auth import open_server_client

    server_client = open_server_client(server_url, timeout=httpx.Timeout(5.0, read=None))
    return create_runner_app(server_client=server_client)


# Decides a sub-agent lookup miss: (session_id, sub_agent_name, parent_entry).
_UnresolvedSubAgentHandler = Callable[[str, str, object], Awaitable[None]]


class SessionAgentMissingError(RuntimeError):
    """The session's agent no longer resolves (for example it was removed).

    A ``RuntimeError`` so every existing spec-resolve handler still catches it;
    the turn route reports it as ``session_agent_missing`` with fork guidance.
    """


async def _resolve_harness_config(
    *,
    agent_id: str | None,
    spec_resolver: SpecResolver | None,
    session_id: str | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    sub_agent_name: str | None = None,
    cwd: Path | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    effective_spec_entry: _SpecEntry | None = None,
    on_unresolved_sub_agent: _UnresolvedSubAgentHandler | None = None,
) -> tuple[str, dict[str, str] | None]:
    """Resolve worker settings for callers that do not dispatch a conversation turn."""
    launch = await _resolve_harness_launch(
        agent_id=agent_id,
        spec_resolver=spec_resolver,
        session_id=session_id,
        model_override=model_override,
        harness_override=harness_override,
        sub_agent_name=sub_agent_name,
        cwd=cwd,
        resource_registry=resource_registry,
        effective_spec_entry=effective_spec_entry,
        on_unresolved_sub_agent=on_unresolved_sub_agent,
    )
    return launch.harness, launch.spawn_env


async def _resolve_harness_launch(
    *,
    agent_id: str | None,
    spec_resolver: SpecResolver | None,
    session_id: str | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    sub_agent_name: str | None = None,
    cwd: Path | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    effective_spec_entry: _SpecEntry | None = None,
    on_unresolved_sub_agent: _UnresolvedSubAgentHandler | None = None,
    genie_permission_mode: str | None = None,
) -> _HarnessLaunch:
    """Resolve harness type + spawn-env from the agent spec.

    :param agent_id: Agent id to resolve the spec for.
    :param spec_resolver: Resolver that returns the spec for *agent_id*.
    :param session_id: Session/conversation id, threaded to the resolver.
    :param model_override: Per-session ``/model`` override, applied to the
        spawn-env model so it takes effect on the SDK harnesses.
    :param harness_override: Per-session brain-harness override (validated
        at session create, forwarded by the server in the message body),
        e.g. ``"pi"``. Replaces the spec's ``executor.config.harness``.
    :param sub_agent_name: For a sub-agent session, the dispatched
        sub-agent's name (e.g. ``"claude_code"``). The bound *agent_id*
        resolves to the PARENT spec, so without this swap a child's turn
        resolves the parent's harness (``claude-sdk``) and the process
        manager respawns — tearing down the child's live ``claude-native``
        terminal ("Bridge closed: terminal resource not found"). When set,
        the parent entry is swapped for the child's — spec AND bundle dir —
        via :func:`_resolve_sub_agent_spec_entry` before harness derivation,
        so the spawn-env advertises the child's bundle rather than the
        parent's. ``None`` for top-level sessions.
    :param cwd: Runtime working directory for harnesses that need it.
    :param effective_spec_entry: Trusted selected spec with launch transforms applied.
    :param on_unresolved_sub_agent: Decides a *sub_agent_name* miss: returns
        to keep the resolved spec (a native/ACP transcript mirror) or raises.
        ``None`` always refuses the miss.
    :returns: Selected harness, spawn environment, and the gated spec that owns them.
    :raises RuntimeError: When a spec_resolver is configured but the spec
        cannot be resolved. Callers catch this to surface a clean error
        rather than spawning an invalid harness subprocess.
    :raises OmnigentError: ``SUB_AGENT_UNRESOLVED`` when *sub_agent_name* is
        not declared in the resolved spec.
    """
    spec_entry = effective_spec_entry
    if spec_entry is None and agent_id and spec_resolver:
        spec_entry = await spec_resolver(agent_id, session_id)
    if spec_entry is not None:
        needs_start_gate = effective_spec_entry is None
        spec = _unwrap_resolved_spec(spec_entry)
        workdir = _resolved_spec_workdir(spec_entry)
        if spec is not None:
            # Swap to the sub-agent's own spec so its harness (not the
            # parent's) drives the turn. Mirrors the POST /v1/sessions and
            # _run_turn_bg swaps; applied here so the harness-HTTP path is
            # sub-agent-aware too, even after a reconnect drops the
            # in-memory _session_sub_agent_names map.
            # The child's bundle dir comes from the same resolution, so the
            # spawn-env below advertises the child's bundle — not the
            # parent's, whose skills and tools the child has no claim to.
            if sub_agent_name and (effective_spec_entry is None or spec.name != sub_agent_name):
                sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                    spec_entry, sub_agent_name
                )
                if sub_entry is None:
                    if on_unresolved_sub_agent is None or session_id is None:
                        raise _sub_agent_unresolved_error(session_id, sub_agent_name, spec_entry)
                    await on_unresolved_sub_agent(session_id, sub_agent_name, spec_entry)
                else:
                    sub_spec = _unwrap_resolved_spec(sub_entry)
                    needs_start_gate = needs_start_gate or sub_spec is not spec
                    spec_entry = sub_entry
                    spec = sub_spec
                    workdir = _resolved_spec_workdir(sub_entry)
            raw_harness = (
                harness_override or spec.executor.config.get("harness") or spec.executor.type
            )
            harness = canonicalize_harness(raw_harness) or raw_harness
            if needs_start_gate:
                spec = await _apply_agent_start_gate(spec, harness)
            spawn_env = _build_spawn_env_from_spec(
                spec,
                raw_harness,
                cwd=cwd,
                workdir=workdir,
                model_override=model_override,
                session_id=session_id,
                resource_registry=resource_registry,
                genie_permission_mode=genie_permission_mode,
            )
            return _HarnessLaunch(harness, spawn_env, _rewrap_like(spec_entry, spec, workdir))

    if spec_resolver is not None:
        # spec_resolver is configured but either agent_id was not provided or
        # the resolver returned no spec. Fail loud rather than silently falling
        # through to the test-only harness and spawning a broken subprocess.
        if not agent_id:
            raise RuntimeError(
                "Cannot select a harness: agent_id is missing and a spec_resolver "
                "is configured. Ensure agent_id is forwarded in the turn body."
            )
        # With a session, the resolver returns None only when the server no
        # longer has the session's agent (a 404, e.g. after the agent is removed).
        missing = SessionAgentMissingError if session_id else RuntimeError
        raise missing(f"No agent spec found for agent_id={agent_id!r}; cannot select a harness.")

    # Fallback for tests that register a custom harness in _HARNESS_MODULES
    # (spec_resolver is None in the test runner).
    return _HarnessLaunch("runner-test-default", None, None)


# The per-harness env var that carries the model into the spawn-env (SDK /
# in-process) harnesses. Used to apply a per-session ``/model`` override at
# highest precedence — see :func:`_build_spawn_env_from_spec`.
_HARNESS_MODEL_ENV_KEY: dict[str, str] = {
    "claude-sdk": "HARNESS_CLAUDE_SDK_MODEL",
    "codex": "HARNESS_CODEX_MODEL",
    "pi": "HARNESS_PI_MODEL",
    "openai-agents": "HARNESS_OPENAI_AGENTS_MODEL",
    "cursor": "HARNESS_CURSOR_MODEL",
    # cursor-native is intentionally omitted here (and from
    # model_override._SDK_MODEL_OVERRIDE_HARNESSES): like the other native CLIs
    # (claude-native, codex-native) it receives the model as a ``--model`` argv
    # at terminal launch (see ``_auto_create_cursor_terminal``), not via a
    # spawn-env var. ``harness_supports_model_override`` already returns True for
    # it because it is a native harness.
    "antigravity": "HARNESS_ANTIGRAVITY_MODEL",
    # Kimi reads ``HARNESS_KIMI_MODEL`` in
    # :mod:`omnigent.inner.kimi_executor`; without this mapping a per-session
    # ``/model`` override would silently drop on the kimi harness path.
    "kimi": "HARNESS_KIMI_MODEL",
    "qwen": "HARNESS_QWEN_MODEL",
    "goose": "HARNESS_GOOSE_MODEL",
    "copilot": "HARNESS_COPILOT_MODEL",
}
_HARNESS_MODEL_ENV_KEY = model_env_keys()


def _compatible_stream_spawn_env(harness: str, value: object) -> dict[str, str]:
    """Keep legacy model overrides without accepting launcher or policy settings."""
    if not isinstance(value, dict):
        raise ValueError("spawn_env must be an object")
    model_key = _HARNESS_MODEL_ENV_KEY.get(canonicalize_harness(harness) or harness)
    if model_key is None or model_key not in value:
        return {}
    model = value[model_key]
    if not isinstance(model, str) or "\0" in model:
        raise ValueError("spawn_env model override must be a string without NUL characters")
    return {model_key: model}


class _SpawnEnvBuilder(Protocol):
    def __call__(
        self,
        spec: object,
        *,
        cwd: Path | None,
        workdir: Path | None,
    ) -> dict[str, str]:
        raise NotImplementedError


class _ModelCopyValue(Protocol):
    def model_copy(self, *, update: Mapping[str, object]) -> object: ...


async def _ensure_session_subagent_router(
    session_id: str,
    harness: str | None,
    *,
    server_client: httpx.AsyncClient | None,
    routing_class: SessionRoutingClass | None = None,
) -> None:
    """Start this session's subagent-routing endpoint.

    Only for the SDK harness families: the native terminals know their own
    bridge directory and start the router from their launch paths, where
    the harness's hooks are also pointed at it.

    Started for Smart Routing sessions only: a plain session must not carry
    the loopback server, its on-disk bearer token, or an in-process hook on
    every ``Task`` for a verdict the server never routes. On the codex SDK
    arm the advertisement also turns generated hooks and the routed-spawn
    tool pre-approvals on, and those spawns already route through
    session-create, so there it takes auto-harness.

    Never raises: ``ensure_session_router_quietly`` owns the bridge-dir
    resolution too, so a hostile or pre-existing ``$TMPDIR`` root cannot
    fail session creation for harnesses that do not even use routing.

    :param session_id: Session/conversation identifier.
    :param harness: Canonical harness name, e.g. ``"claude-sdk"``.
    :param server_client: Runner→server client the relay forwards on.
        ``None`` (in-process tests) skips the start.
    :param routing_class: The session's Smart Routing class. ``None``
        reads whatever was stamped at session init, which for an unknown
        session is the plain class.
    """
    from omnigent.runner.subagent_routing import ensure_session_router_quietly

    if is_native_harness(harness):
        return
    resolved = routing_class if routing_class is not None else session_routing_class(session_id)
    ensure_session_router_quietly(
        session_id,
        server_client=server_client,
        harness=harness,
        routing_class=resolved,
    )


def _build_spawn_env_from_spec(
    spec: AgentSpec,
    harness: str,
    *,
    cwd: Path | None = None,
    workdir: Path | None = None,
    model_override: str | None = None,
    session_id: str | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    genie_permission_mode: str | None = None,
) -> dict[str, str] | None:
    """Build spawn-env from spec — mirrors workflow.py's helpers.

    :param spec: The resolved agent spec.
    :param harness: Requested harness, including any ``acp:<slug>`` selection.
    :param cwd: Runtime working directory for harnesses that need it.
    :param workdir: Bundle workdir, threaded to the builders.
    :param session_id: Session/conversation id, used to hand the harness
        this session's subagent-routing endpoint. ``None`` omits it.
    :param model_override: The per-session ``/model`` override, e.g.
        ``"claude-sonnet-4-6"``, or ``None``. When set, it selects the effective
        executor model before provider defaults or catalog discovery, so
        ``/model`` actually takes effect on
        the SDK / in-process harnesses. (The native CLIs honor the override
        via ``--model`` in :func:`_build_claude_native_base_args`; the
        SDK harnesses have no such arg, so the override must land in the
        env var here.)
    :returns: The spawn-env dict, or ``None`` for native / unknown harnesses.
    """
    # Namespaced generic-ACP ids (``acp:<slug>``) canonicalize to ``acp`` so the
    # dispatch, model-key lookup, and logging below all key off the base harness;
    # the concrete agent's slug must also reach the command and model resolvers.
    requested_harness = harness
    harness = canonicalize_harness(harness) or harness
    if requested_harness.startswith("acp:"):
        spec = dataclasses.replace(
            spec,
            executor=dataclasses.replace(
                spec.executor, config={**spec.executor.config, "harness": requested_harness}
            ),
        )
    from omnigent.sandbox.copy_on_write import validate_copy_on_write_harness

    try:
        validate_copy_on_write_harness(getattr(spec, "os_env", None), harness)
    except ValueError as exc:
        raise _CopyOnWriteSetupError(str(exc)) from exc
    effective_spec = spec
    from omnigent.inference_config import load_runtime_inference_config, parse_inference_config

    has_inference_bindings = bool(parse_inference_config(load_runtime_inference_config()))
    if has_inference_bindings and dataclasses.is_dataclass(spec):
        declared_harness = str(spec.executor.config.get("harness") or "")
        identity = (
            requested_harness
            if requested_harness.startswith("acp:")
            else declared_harness
            if harness == "acp" and declared_harness.startswith("acp:")
            else harness
        )
        effective_spec = dataclasses.replace(
            spec,
            executor=dataclasses.replace(
                spec.executor,
                config={**spec.executor.config, "harness": identity},
                model=model_override if model_override is not None else spec.executor.model,
            ),
        )
    if model_override is not None:
        executor = getattr(spec, "executor", None)
        if (
            not has_inference_bindings
            and dataclasses.is_dataclass(spec)
            and dataclasses.is_dataclass(executor)
        ):
            effective_spec = dataclasses.replace(
                spec, executor=dataclasses.replace(spec.executor, model=model_override)
            )
        elif hasattr(spec, "model_copy") and hasattr(executor, "model_copy"):
            copied_executor = cast(_ModelCopyValue, executor).model_copy(
                update={"model": model_override}
            )
            effective_spec = cast(
                AgentSpec,
                cast(_ModelCopyValue, spec).model_copy(update={"executor": copied_executor}),
            )
    acp_default_model: str | None = None
    if harness == "acp":
        from omnigent.models.model_catalog import _acp_launch_model, validate_acp_model

        policy_spec = effective_spec if has_inference_bindings else spec
        acp_default_model = _acp_launch_model(policy_spec)
        validate_acp_model(policy_spec, acp_default_model)
        validate_acp_model(policy_spec, model_override)
    try:
        from omnigent.runtime.workflow import (
            _build_acp_cli_spawn_env,
            _build_acp_spawn_env,
            _build_antigravity_spawn_env,
            _build_claude_sdk_spawn_env,
            _build_codex_spawn_env,
            _build_copilot_spawn_env,
            _build_cursor_spawn_env,
            _build_genie_spawn_env,
            _build_goose_spawn_env,
            _build_hermes_spawn_env,
            _build_kimi_spawn_env,
            _build_openai_agents_sdk_spawn_env,
            _build_pi_spawn_env,
            _build_qwen_spawn_env,
        )

        if harness == "claude-sdk":
            env = _build_claude_sdk_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "codex":
            env = _build_codex_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            env["HARNESS_CODEX_SKILLS_DIR"] = (
                str(resource_registry.codex_skills_dir(session_id))
                if resource_registry is not None and session_id is not None
                else ""
            )
        elif harness == "genie":
            env = _build_genie_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            mode = genie_permission_mode or GENIE_UNKNOWN_PERMISSION_MODE
            if mode not in PERMISSION_LAUNCH_ARGS["genie"]:
                _logger.warning(
                    "unknown genie permission mode %r; the session asks for approval",
                    genie_permission_mode,
                )
                mode = GENIE_UNKNOWN_PERMISSION_MODE
            # Always set, so an ambient value can't reach Genie; a caller with no mode asks.
            env[GENIE_PERMISSION_MODE_ENV] = mode
            env["HARNESS_GENIE_SKILLS_DIR"] = (
                str(resource_registry.codex_skills_dir(session_id))
                if resource_registry is not None and session_id is not None
                else ""
            )
        elif harness == "pi":
            env = _build_pi_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "openai-agents":
            env = _build_openai_agents_sdk_spawn_env(effective_spec)
        elif harness == "cursor":
            env = _build_cursor_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "antigravity":
            env = _build_antigravity_spawn_env(effective_spec)
        elif harness == "kimi":
            env = _build_kimi_spawn_env(effective_spec, cwd=cwd)
        elif harness == "hermes":
            env = _build_hermes_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "qwen":
            env = _build_qwen_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "goose":
            env = _build_goose_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "acp":
            env = _build_acp_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            # Reset uses the original default even when the process launched
            # with a session override. Empty defers to the vendor's first model.
            env["HARNESS_ACP_DEFAULT_MODEL"] = acp_default_model or ""
        elif harness == "copilot":
            env = _build_copilot_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness in ACP_CLI_HARNESSES:
            # Builtin ACP CLI harnesses (one catalog row each) share a single
            # builder; the row supplies the command, label, and install info.
            env = _build_acp_cli_spawn_env(
                effective_spec, harness=harness, cwd=cwd, workdir=workdir, session_id=session_id
            )
        else:
            builder_path = spawn_env_builders().get(harness)
            if builder_path is not None:
                builder = load_object(builder_path)
                if not callable(builder):
                    raise TypeError(f"spawn environment builder {builder_path!r} is not callable")
                env = cast(_SpawnEnvBuilder, builder)(
                    effective_spec,
                    cwd=cwd,
                    workdir=workdir,
                )
            else:
                # Native terminal harnesses and unknown harnesses build env elsewhere.
                return None
    except ImportError:
        return None

    if env is not None:
        from omnigent.inner.agent_env import desktop_session_passthrough, strip_desktop_session_env

        env = strip_desktop_session_env(env)
        env.update(desktop_session_passthrough(effective_spec.os_env))
        if resource_registry is not None and session_id is not None:
            env.update(resource_registry.client_surface_env(session_id))

    if (
        env is not None
        and spec.os_env is not None
        and spec.os_env.sandbox is not None
        and any(p.copy_on_write for p in spec.os_env.sandbox.write_path_specs)
    ):
        from omnigent.sandbox.copy_on_write import (
            SHARED_ENVIRONMENT_VAR,
            export_shared_environment,
        )

        try:
            if resource_registry is None or session_id is None:
                raise ValueError("copy_on_write harnesses require a session resource registry")
            environment = resource_registry.resolve_environment(
                session_id, DEFAULT_ENVIRONMENT_ID, spec
            )
            policy = getattr(environment, "sandbox", None)
            if policy is None:
                raise ValueError("copy_on_write requires a local sandbox environment")
            environment.prepare_sandbox(policy)
            env[SHARED_ENVIRONMENT_VAR] = export_shared_environment(policy)
        except ValueError as exc:
            raise _CopyOnWriteSetupError(str(exc)) from exc

    # Point the harness process at this session's subagent-routing endpoint
    # when one is running (started at session init). Scoped to *harness* so a
    # codex executor beneath a claude session never sees the codex router vars
    # carrying the parent's session id. Empty when the session has no router.
    if env is not None and session_id:
        from omnigent.runner.subagent_routing import session_router_env

        env.update(session_router_env(session_id, harness))
        if harness in CODEX_CANONICAL_HARNESSES:
            # A Smart Routing turn or spawn can land on a gateway arm codex's
            # bundled catalog has no entry for, so the session replaces that
            # catalog. Plain sessions get nothing here and never pay the
            # ``codex debug models`` probe.
            from omnigent.inner.codex_executor import codex_extended_catalog_env

            env.update(
                codex_extended_catalog_env(session_routing_class(session_id).routing_enabled)
            )

    # Per-session ``/model`` override wins over everything the builder baked
    # into HARNESS_<H>_MODEL. Without this, `/model` is recorded in the
    # readout but the turn still uses the provider/catalog default.
    if model_override and env is not None:
        model_key = _HARNESS_MODEL_ENV_KEY.get(harness)
        # The Copilot builder already applied the override, resolved against the
        # selected provider's model aliases.
        if model_key is not None and harness != "copilot":
            env[model_key] = model_override

    # Routing visibility: log the resolved gateway target so operators can
    # confirm which provider a turn actually hits (api.anthropic.com /
    # api.openai.com for a key, vs a Databricks profile). Logged here in the
    # runner process (INFO is emitted) rather than the harness subprocess
    # (which suppresses inner.* INFO). ``base_url`` is empty for the legacy
    # ``profile:`` path (resolved downstream by ucode); the profile still
    # identifies the Databricks target.
    if env is not None:
        prefix = f"HARNESS_{harness.upper().replace('-', '_')}"
        _logger.info(
            "%s gateway routing: gateway=%s base_url=%s profile=%s model=%s",
            harness,
            env.get(f"{prefix}_GATEWAY"),
            # A harness that carries per-family URLs (pi) sets only the plural
            # ``_BASE_URLS`` JSON; without the fallback it logs base_url=None.
            env.get(f"{prefix}_GATEWAY_BASE_URL") or env.get(f"{prefix}_GATEWAY_BASE_URLS"),
            env.get(f"{prefix}_DATABRICKS_PROFILE"),
            env.get(_HARNESS_MODEL_ENV_KEY.get(harness, f"{prefix}_MODEL")),
            extra={"session_id": session_id},
        )
    return env


# ── Agent-start policy gate ────────────────────────────────────────────


async def _apply_agent_start_gate(
    spec: AgentSpec,
    harness: str,
) -> AgentSpec:
    """Apply launch-policy transforms before deriving a worker's spawn environment.

    Preserve the declared spec so non-idempotent transforms apply once per
    resolution. DENY/ASK verdicts never gate agent start; see
    :meth:`RunnerToolPolicyGate.evaluate_agent_start`.
    """
    from omnigent.runner.policy import RunnerToolPolicyGate

    gate = RunnerToolPolicyGate.from_spec(spec)
    if gate.is_empty:
        return spec

    sandbox_dict: _JsonObject | None = None
    if spec.os_env is not None and spec.os_env.sandbox is not None:
        from omnigent.inner.os_env_serialization import encode_sandbox_spec

        sandbox_dict = cast(_JsonObject, encode_sandbox_spec(spec.os_env.sandbox))

    start_data = await gate.evaluate_agent_start(
        {
            "agent_name": getattr(spec, "name", None) or "",
            "harness": harness,
            "sandbox": sandbox_dict,
        },
    )
    if start_data is not None:
        spec = dataclasses.replace(spec, os_env=copy.deepcopy(spec.os_env))
        _apply_sandbox_override_from_start_data(spec, start_data)
    return spec


def _apply_sandbox_override_from_start_data(
    spec: AgentSpec,
    start_data: object,
) -> None:
    """Apply the start probe's composed sandbox transform to *spec*.

    The ``enforce_sandbox`` policy returns replacement data shaped as
    ``{"name": "sys_agent_start", "arguments": {"sandbox": {...}}}``. This
    extracts the ``sandbox`` dict and mutates ``spec.os_env`` in-place.

    :param spec: The agent spec (``AgentSpec``) — mutated in-place.
    :param start_data: The composed transform payload from
        :meth:`RunnerToolPolicyGate.evaluate_agent_start`, expected to be a
        mapping with ``arguments.sandbox``.
    """
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    if not isinstance(start_data, Mapping):
        return
    args = start_data.get("arguments")
    if not isinstance(args, Mapping):
        return
    sandbox_override = args.get("sandbox")
    if not isinstance(sandbox_override, Mapping):
        return

    if spec.os_env is None:
        spec.os_env = OSEnvSpec()
    if spec.os_env.sandbox is None:
        spec.os_env.sandbox = OSEnvSandboxSpec()

    for key, value in sandbox_override.items():
        if hasattr(spec.os_env.sandbox, key):
            setattr(spec.os_env.sandbox, key, value)
