"""Forward Codex app-server notifications into Omnigent sessions."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import re
import shlex
import textwrap
import urllib.error
import urllib.request
import weakref
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

import httpx

from omnigent.codex_approval_modes import codex_permission_preset_from_thread_settings
from omnigent.debug_logging import debug_event
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.harnesses.claude_native.bridge import url_component
from omnigent.harnesses.codex_egress import (
    CERTIFICATE_REMEDIATION,
    certificate_failure_message,
    is_connection_retry,
)
from omnigent.harnesses.codex_native import side_chat
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
    CodexMessage,
    client_for_transport,
    codex_rejects_request_method,
    is_stale_active_turn_error,
    read_turn_user_message_client_ids,
)
from omnigent.harnesses.codex_native.bridge import (
    CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
    CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS,
    MCP_STARTUP_STARTING,
    MCP_STARTUP_STATES,
    CodexNativeBridgeState,
    CodexSteeredInput,
    DeveloperInstructionsReadState,
    clear_active_turn_id_if_matches,
    clear_certificate_failure,
    codex_config_revision,
    codex_home_for_bridge_dir,
    fail_pending_mcp_startup,
    pending_mcp_servers,
    read_bridge_state,
    read_certificate_failure,
    read_child_usage_baselines,
    read_codex_config_developer_instructions_state,
    read_codex_config_effort,
    read_codex_config_model,
    read_mcp_startup,
    record_acknowledged_turn_id,
    record_child_usage_baseline,
    record_steered_input,
    settle_pending_mcp_startup,
    take_steered_inputs,
    update_active_turn_id,
    update_mcp_server_startup,
    update_thread_id,
    write_bridge_state,
)
from omnigent.harnesses.codex_native.elicitation import (
    codex_elicitation_id,
)
from omnigent.harnesses.codex_native.elicitation import (
    is_codex_request_id as _is_codex_request_id,
)
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.native._native_forwarder_health import (
    note_post_success as note_native_post_success,
)
from omnigent.native._native_forwarder_health import (
    record_post_failure as record_native_post_failure,
)
from omnigent.native._native_post_delivery import (
    RepostResult,
    append_dead_letter,
    post_may_have_been_delivered,
    replay_dead_letters,
)
from omnigent.native._native_supersession import (
    clear_replacement_create_body,
    post_clear_supersession,
    unfiled_clear_replacement_body,
)
from omnigent.process_logging import log_info_once
from omnigent.runner.launch_failure import is_codex_provider_auth_failure
from omnigent.runner.turn_routing import (
    is_routed_prompt_block_reason,
    pending_replay_owed,
)
from omnigent.runtime.tool_output import cap_tool_output
from omnigent.session_event_batch import MAX_SESSION_EVENT_REQUEST_BYTES
from omnigent.util.http_retry import RateLimitGate, retry_wait_seconds, wait_out_rate_limits
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)

_AGENT_NAME = "codex-native-ui"
# Call id prefix of the end-of-turn diff summary, which the model never sees.
_TURN_DIFF_CALL_ID_PREFIX = "codex_turn_diff_"
_SUBSCRIBE_RETRY_DELAY_SECONDS = 0.2
# Bounds the first ``thread/resume`` attempt, which holds the session's delivery
# scope: an unanswered resume would otherwise block every live post. Each timed-out
# retry doubles the bound, up to the max, so a resume slower than the first bound
# (but within the max) still completes.
_SUBSCRIBE_RESUME_TIMEOUT_SECONDS = 30.0
_SUBSCRIBE_RESUME_MAX_TIMEOUT_SECONDS = 240.0
_NO_ROLLOUT_FRAGMENT = "no rollout found for thread id"
# A freshly created thread passes through a second transient state: its rollout
# file exists but is still empty (the TUI created the thread but no turn has
# populated it yet), and ``thread/resume`` then fails with a thread-store
# "... rollout ... is empty" error. Treated as the same retryable not-ready
# state as a missing rollout. Acute with the fresh-launch host auto-create,
# whose listener races the TUI's just-created empty rollout.
_EMPTY_ROLLOUT_FRAGMENT = "is empty"
# Multi-agent v2 refuses ``thread/resume`` for a sub-agent thread that has not
# been loaded through its parent. Codex's own hint is ``thread/read`` with
# ``includeTurns: true``, which returns the same ``{"thread": Thread}`` shape.
_UNLOADED_SUBAGENT_FRAGMENT = "cannot resume an unloaded multi-agent v2 sub-agent"
_POST_MAX_ATTEMPTS = 3
_POST_RETRY_DELAY_SECONDS = 0.1
_POST_RETRY_MAX_DELAY_SECONDS = 30.0
# Each timed-out attempt doubles the next deadline up to this cap; a fixed
# deadline below the server's latency would never be acknowledged.
_POST_RETRY_MAX_TIMEOUT_SECONDS = 60.0
_POST_RETRY_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_DURABLE_ITEM_POST_TIMEOUT_SECONDS = 5.0
_SOURCE_ID_MAX_CHARS = 256
# Startup dead-letter replay budget (#1579). Bounded so a large dead-letter file
# or a slow/hung server cannot stall forwarder startup: each re-POST is a single
# attempt (its natural retry is the next startup) with a short timeout (vs the
# 30s live client default) so a hung server fails fast; at most
# ``_REPLAY_MAX_RECORDS`` are sent and the whole drain is abandoned after
# ``_REPLAY_DEADLINE_SECONDS``. Leftovers are deferred to a later startup.
_REPLAY_MAX_RECORDS = 500
_REPLAY_POST_TIMEOUT_SECONDS = 5.0
_REPLAY_DEADLINE_SECONDS = 30.0
_DELTA_FLUSH_INTERVAL_SECONDS = 0.2
_DELTA_FLUSH_CHAR_THRESHOLD = 8 * 1024
# Transient output can be discarded because completed items are persisted
# separately. Bound queued text so a slow relay cannot create hours of lag.
_DELTA_QUEUE_CHAR_LIMIT = 256 * 1024
_DELTA_POST_TIMEOUT_SECONDS = 5.0
# Preserve healthy queued deltas briefly at ordering boundaries. If they do not
# drain, shed the remaining previews and wait only for the current bounded POST.
_DELTA_FLUSH_GRACE_SECONDS = 1.0
# Bound the post-shedding wait below the runner's 10s cancellation budget and
# above the delta POST deadline.
_DELTA_MARKER_TIMEOUT_SECONDS = 6.0
_EXTERNAL_REASONING_EFFORT_CHANGE_TYPE = "external_reasoning_effort_change"
# Context-compaction progress edge. Publishes the same
# ``response.compaction.in_progress`` / ``response.compaction.completed`` SSE
# the AP-side compaction path emits, so the web UI shows its "Compacting
# conversation…" spinner while Codex compacts. Payload: ``{"status": ...}``.
_EXTERNAL_COMPACTION_STATUS_TYPE = "external_compaction_status"
# Codex ThreadItem type for a context compaction, and the thread-level
# notification Codex emits when compaction finishes. (Codex 5.1-Codex-Max+
# auto-compacts mid-turn.) Sourced from the Codex app-server protocol enums;
# handlers are harmless no-ops if a build spells these differently.
_CODEX_COMPACTION_ITEM_TYPE = "contextCompaction"
_CODEX_THREAD_COMPACTED_METHOD = "thread/compacted"
# In-progress turns in ``thread/resume`` identify items by position, not by
# the native ids their live notifications carry.
_CODEX_RESUME_POSITION_ITEM_ID = re.compile(r"item-\d+")
# How often the forwarder claims pending ``/side`` questions from the bridge dir.
# The executor writes one and returns, so this is the delay before the side chat
# starts; a fork is cheap, so poll fast enough to feel immediate.
_SIDE_CHAT_POLL_SECONDS = 0.5
# Transient reasoning (chain-of-thought) delta — the reasoning analogue of
# ``external_output_text_delta``. Nothing is persisted; it publishes
# ``response.reasoning_text.delta`` (preceded by ``response.reasoning.started``
# when ``data.started`` is true) so the web UI paints a live reasoning block.
_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE = "external_output_reasoning_delta"
_CODEX_STREAMING_DELTA_METHODS = frozenset(
    {
        "item/agentMessage/delta",
        "item/plan/delta",
        "item/commandExecution/outputDelta",
        "item/reasoning/textDelta",
        "item/reasoning/summaryTextDelta",
    }
)
_EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE = "external_codex_collaboration_mode_change"
# Per-attempt client budget for the elicitation long-poll, slightly above
# the server-side wait (``_CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S``) so
# the server's own timeout (empty-body fail-ask) wins over a client cut.
# Also reused as the total re-POST budget across severed long-polls.
_CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS = 86405.0
# Fail unreachable-server connects fast into the backoff loop instead of
# inheriting the day-long read budget.
_CODEX_ELICITATION_CONNECT_TIMEOUT_SECONDS = 30.0
# First retry must land inside the server's re-park grace (proxies sever
# idle long-polls); later retries back off.
_CODEX_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS = 1.0
_CODEX_ELICITATION_RETRY_MAX_BACKOFF_SECONDS = 30.0
# A POST held at least this long before failing was severed by the gateway at
# its request cap, not refused by a sick server, so its retry must not back off
# — see the backoff reset in :func:`_post_codex_elicitation_request`.
_CODEX_ELICITATION_HELD_POLL_FLOOR_SECONDS = 10.0
_CODEX_MCP_ELICITATION_REQUEST_METHOD = "mcpServer/elicitation/request"
# Per-server MCP startup progress (issue #2058). Codex runs an MCP
# startup round when a thread starts, but delivers the per-server
# ``mcpServer/startupStatus/updated`` edges ONLY to the connection that
# owns the thread (the TUI) — verified against codex 0.142.5 — so this
# observer connection cannot passively mirror them. Instead the round is
# SYNTHESIZED: at forwarder start the config-declared servers are
# recorded as ``starting`` (true — codex boots them all at thread start)
# in the bridge dir and posted to Omnigent as ``external_mcp_startup``; the
# round is settled (unresolved entries dropped) when the first
# model-produced item arrives or the thread goes idle after a turn —
# codex defers turn EXECUTION until startup ends, so model output (and
# the later idle edge) proves the round is over — or when the
# config-derived startup window elapses. ``cancelled`` states are
# recorded locally by the Stop path. The notification handler is kept as
# a zero-cost path for any delivery codex broadens later (it fully
# supersedes synthesis when edges do arrive).
_CODEX_MCP_STARTUP_STATUS_METHOD = "mcpServer/startupStatus/updated"
_CODEX_THREAD_STATUS_CHANGED_METHOD = "thread/status/changed"
_EXTERNAL_MCP_STARTUP_TYPE = "external_mcp_startup"
_CODEX_THREAD_GOAL_GET_METHOD = "thread/goal/get"
_CODEX_THREAD_GOAL_UPDATED_METHOD = "thread/goal/updated"
_CODEX_THREAD_GOAL_CLEARED_METHOD = "thread/goal/cleared"
_CODEX_THREAD_GOAL_METHODS = frozenset(
    {_CODEX_THREAD_GOAL_UPDATED_METHOD, _CODEX_THREAD_GOAL_CLEARED_METHOD}
)
# The goal is read while the subscription holds the session's delivery scope, so
# an unanswered read must not hold back the session's live posts.
_THREAD_GOAL_READ_TIMEOUT_SECONDS = 5.0
_EXTERNAL_BACKGROUND_WORK_TYPE = "external_background_work"
# Goal states that stop the goal, mapped to the failure the sidebar shows.
_GOAL_STOPPED_FAILURE_OUTPUT = {
    "usageLimited": "Codex stopped the goal: usage limit reached.",
    "budgetLimited": "Codex stopped the goal: token budget reached.",
}
_CODEX_BACKGROUND_TERMINALS_LIST_METHOD = "thread/backgroundTerminals/list"
# A running background terminal is listed again at this interval until none is left.
_BACKGROUND_TERMINAL_POLL_SECONDS = 3.0
# A settled turn's terminal event waits on one listing, so the wait is bounded.
_BACKGROUND_TERMINAL_LIST_TIMEOUT_SECONDS = 5.0
_SYSTEM_ERROR_FAILURE_OUTPUT = (
    "Codex reported a system error on this thread. Open the terminal for details."
)
# Codex bounds each MCP server's spawn+handshake by its per-server
# ``startup_timeout_sec`` (codex default 10s); the round cannot outlive
# the slowest server's budget. The synthesis settle timer mirrors that
# bound, with floor/grace/cap keeping a misconfigured value sane.
_MCP_STARTUP_DEFAULT_TIMEOUT_SECONDS = 10.0
_MCP_STARTUP_SETTLE_GRACE_SECONDS = 15.0
_MCP_STARTUP_SETTLE_MAX_SECONDS = 240.0
_CODEX_TOOL_REQUEST_USER_INPUT_METHOD = "item/tool/requestUserInput"
_CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD = "item/commandExecution/requestApproval"
_CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD = "item/fileChange/requestApproval"
_CODEX_PERMISSIONS_REQUEST_APPROVAL_METHOD = "item/permissions/requestApproval"
_CODEX_FILE_CHANGE_PATCH_UPDATED_METHOD = "item/fileChange/patchUpdated"
# Events wait on user-message recovery, so a hung resume would hold back the turn's approvals.
_USER_MESSAGE_RECOVERY_TIMEOUT_SECONDS = _SUBSCRIBE_RESUME_TIMEOUT_SECONDS
_CODEX_EXEC_COMMAND_APPROVAL_METHOD = "execCommandApproval"
_CODEX_APPLY_PATCH_APPROVAL_METHOD = "applyPatchApproval"
_CODEX_SERVER_REQUEST_RESOLVED_METHOD = "serverRequest/resolved"
_EXTERNAL_SESSION_INTERRUPTED_TYPE = "external_session_interrupted"
_EXTERNAL_ELICITATION_RESOLVED_TYPE = "external_elicitation_resolved"
# Sessions event carrying a Codex plan mapped to the todo-list schema so the
# web TodoPanel renders it like Claude's TodoWrite output.
_EXTERNAL_SESSION_TODOS_TYPE = "external_session_todos"
# Codex AgentControl child-spawn event fields.
_CODEX_COLLAB_AGENT_ITEM_TYPE = "collabAgentToolCall"
_CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE = "subAgentActivity"
_CODEX_COLLAB_SPAWN_TOOL = "spawnAgent"
_CODEX_COLLAB_RUNNING_STATUSES = frozenset({"pendingInit", "running"})
_CODEX_COLLAB_FAILED_STATUSES = frozenset({"errored", "notFound"})
# Codex turn.status values for a turn that is still running.
_CODEX_ACTIVE_TURN_STATUSES = frozenset({"inProgress", "in_progress"})
# Omnigent control event type sent when a Codex child thread is discovered.
_EXTERNAL_CODEX_SUBAGENT_START_TYPE = "external_codex_subagent_start"
# Items that register child threads stay on the ordered parent path so a
# child's lane only ever starts after its Omnigent session exists.
_CODEX_CHILD_REGISTRATION_ITEM_TYPES = frozenset(
    {_CODEX_COLLAB_AGENT_ITEM_TYPE, _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE}
)
# Child events handled at once across all sub-agent lanes.
_CHILD_DELIVERY_CONCURRENCY = 8
# A child event older than this when delivered means its lane is backlogged.
_CHILD_DELIVERY_LAG_WARNING_SECONDS = 30.0
# Upper bound on draining queued child events at forwarder shutdown.
_CHILD_DELIVERY_DRAIN_TIMEOUT_SECONDS = 10.0
_ChildModelSource = Literal["requested", "snapshot", "started"]
# Weakest first: a weaker source never replaces a child model from a stronger one.
_CHILD_MODEL_SOURCE_RANK: dict[_ChildModelSource, int] = {
    "requested": 0,
    "snapshot": 1,
    "started": 2,
}
# Bounds the inline Codex reads that link an unregistered thread to the parent.
_CODEX_THREAD_LINEAGE_READ_TIMEOUT_SECONDS = 5.0
_CODEX_THREAD_LINEAGE_MAX_DEPTH = 4
_PLAN_IMPLEMENTATION_QUESTION_ID = "plan_implementation"
_PLAN_IMPLEMENTATION_TITLE = "Implement this plan?"
_PLAN_IMPLEMENTATION_YES = "Yes, implement this plan"
_PLAN_IMPLEMENTATION_CLEAR_CONTEXT = "Yes, clear context and implement"
_PLAN_IMPLEMENTATION_NO = "No, stay in Plan mode"
_PLAN_IMPLEMENTATION_CODING_MESSAGE = "Implement the plan."
_PLAN_IMPLEMENTATION_CLEAR_CONTEXT_PREFIX = (
    "A previous agent produced the plan below to accomplish the user's task. "
    "Implement the plan in a fresh context. Treat the plan as the source of "
    "user intent, re-read files as needed, and carry the work through "
    "implementation and verification."
)
# Default-mode ``request_user_input_async`` questions ride on an ``agentMessage``
# item; the Codex TUI answers them with a tagged user message.
_CODEX_ASYNC_QUESTION_TOOL = "request_user_input_async"
_CODEX_ASYNC_QUESTION_REQUEST_PREFIX = "async_question:"
_CODEX_ASYNC_QUESTION_REPLY_TAG = "send_user_message_question_reply"
_CODEX_ASYNC_QUESTION_REPLY_OPEN_PATTERN = re.compile(rf"<{_CODEX_ASYNC_QUESTION_REPLY_TAG}>\s*")
_CODEX_ASYNC_QUESTION_REPLY_CLOSE_PATTERN = re.compile(rf"\s*</{_CODEX_ASYNC_QUESTION_REPLY_TAG}>")
_CODEX_ELICITATION_REQUEST_METHODS = frozenset(
    {
        _CODEX_MCP_ELICITATION_REQUEST_METHOD,
        _CODEX_TOOL_REQUEST_USER_INPUT_METHOD,
        _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD,
        _CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD,
        _CODEX_PERMISSIONS_REQUEST_APPROVAL_METHOD,
        _CODEX_EXEC_COMMAND_APPROVAL_METHOD,
        _CODEX_APPLY_PATCH_APPROVAL_METHOD,
    }
)

# Turn-error surfacing. Codex reports failures through a standalone ``error``
# notification and on terminal turn boundaries via ``turn.error`` / failed
# status. The forwarder handles both, plus the older ``error`` ThreadItem
# fallback, so every non-retrying failure reaches the session UI.
#
# ``codexErrorInfo`` is the app-server's structured classification (e.g.
# ``unauthorized``, ``usage_limit_exceeded``); auth-class values get a re-auth
# hint. httpStatusCode 401/403 is treated as auth too. Values are stored and
# compared case-insensitively: the app-server enum serializes as lowercase
# snake_case (``unauthorized``), but older/alternate spellings (``Unauthorized``)
# are matched too.
_CODEX_ERROR_ITEM_TYPE = "error"
# A ``userPromptSubmit`` hook run that ends ``blocked`` (non-zero exit or
# ``decision: block``) or ``stopped`` (``continue: false``) ends the turn before
# any model call; the labels mirror the Codex TUI's wording.
_CODEX_HOOK_COMPLETED_METHOD = "hook/completed"
_CODEX_PROMPT_SUBMIT_HOOK_EVENT = "userPromptSubmit"
_CODEX_HALTED_PROMPT_HOOK_LABELS: dict[str, str] = {
    "blocked": "Blocked by hook",
    "stopped": "Stopped by hook",
}
# Hook output entries addressed to the model rather than the user.
_CODEX_HOOK_CONTEXT_ENTRY_KIND = "context"
_CODEX_AUTH_ERROR_INFO = frozenset({"unauthorized"})
_CODEX_AUTH_HTTP_STATUS = frozenset({401, 403})
# Message-substring fallback for app-server versions that omit codexErrorInfo.
# Surface-only, so recall is favored over precision: a false positive only
# appends a re-auth hint to an already-failed turn.
_CODEX_AUTH_ERROR_FRAGMENTS = (
    "unauthorized",
    "authentication",
    "not logged in",
    "not authenticated",
    "log in",
    "login",
    "sign in",
    "re-authenticate",
    "reauthenticate",
    "credentials",
    "access token",
    "token expired",
    "expired token",
    "session expired",
    "api key",
)
# A standalone 401/403 status token; the lookarounds keep a request-id UUID
# segment (``...-4013-...``, ``a401...``) from matching.
_CODEX_AUTH_HTTP_STATUS_TOKEN = re.compile(r"(?<![\w-])40[13](?![\w-])")
# Explicit rate limits ("last status: 429 Too Many Requests") are never auth.
_CODEX_RATE_LIMIT_ERROR = re.compile(r"(?<![\w-])429(?![\w-])|too many requests|rate[ _-]limit")
_CODEX_ERROR_KIND_AUTH = "auth"
_CODEX_ERROR_KIND_GENERIC = "generic"
_CODEX_ERROR_KIND_SAFETY = "safety"
# Codex reports provider safety refusals only as message text.
_CODEX_SAFETY_BLOCK_FRAGMENT = "blocked by our safety systems"
_CODEX_SAFETY_DROP_TIMEOUT_SECONDS = 10.0
_STEER_REDELIVERY_TIMEOUT_SECONDS = 10.0
_CODEX_REAUTH_HINT = "If this looks like an auth issue, running `codex login` may help."
_CODEX_OUTPUT_LIMIT_ERROR = "Incomplete response returned, reason: max_output_tokens"
_CODEX_OUTPUT_LIMIT_HINT = (
    "The model reached its response length limit. Ask it to continue or split "
    "the request into smaller parts."
)
# Budget/quota exhaustion from the AI gateway: the gateway returns HTTP 403 +
# PERMISSION_DENIED for these, which looks like auth to the generic checks —
# it isn't. Re-authenticating cannot resolve a spending limit.
_CODEX_BUDGET_EXHAUSTED_FRAGMENTS = (
    "has reached its limit",
    "rate limit is set to 0",
)
# A workspace IP access list refusal is also an HTTP 403; signing in cannot clear it.
_CODEX_IP_ACCESS_LIST_FRAGMENTS = ("blocked by databricks ip acl",)


@dataclass
class _ForwarderTarget:
    """
    Mutable AP/Codex target currently owned by the forwarder.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param thread_id: Codex app-server thread id, e.g.
        ``"0196..."``.
    :param delta_coalescer: Text-delta coalescer posting to
        ``session_id``.
    :param usage_coalescer: Token-usage coalescer posting to
        ``session_id``.
    :param elicitation_tracker: Background Codex elicitation hook
        tracker posting to ``session_id``.
    """

    session_id: str
    thread_id: str
    delta_coalescer: _OutputTextDeltaCoalescer
    usage_coalescer: _SessionUsageCoalescer
    elicitation_tracker: _CodexElicitationTaskTracker


@dataclass(frozen=True)
class _QueuedChildEvent:
    """One child-thread notification waiting on its lane."""

    deliver: Callable[[], Awaitable[None]]
    enqueued_at: float


@dataclass
class _CodexChildStream:
    """Child output and turn identity, independent of the parent's disk bridge."""

    state: _CodexForwarderState
    delta_coalescer: _OutputTextDeltaCoalescer
    active_turn_id: str | None = None
    terminal_turn_ids: set[str] = field(default_factory=set)
    # Ordered lane so a busy child never blocks the parent's notifications.
    delivery_queue: asyncio.Queue[_QueuedChildEvent | None] = field(default_factory=asyncio.Queue)
    delivery_worker: asyncio.Task[None] | None = None
    last_lag_warning_at: float | None = None

    def enqueue(self, queued: _QueuedChildEvent, slots: asyncio.Semaphore) -> None:
        """Queue one child event and start the lane's worker if needed."""
        self.delivery_queue.put_nowait(queued)
        if self.delivery_worker is None or self.delivery_worker.done():
            self.delivery_worker = asyncio.create_task(
                self._deliver(slots), name="codex-native-child-delivery"
            )

    async def _deliver(self, slots: asyncio.Semaphore) -> None:
        """Deliver this child's events in order, sharing the global post budget."""
        loop = asyncio.get_running_loop()
        while (queued := await self.delivery_queue.get()) is not None:
            waited = loop.time() - queued.enqueued_at
            if waited >= _CHILD_DELIVERY_LAG_WARNING_SECONDS and (
                self.last_lag_warning_at is None
                or loop.time() - self.last_lag_warning_at >= _CHILD_DELIVERY_LAG_WARNING_SECONDS
            ):
                self.last_lag_warning_at = loop.time()
                _logger.warning(
                    "Codex child delivery is backlogged: waited=%.1fs queued=%d",
                    waited,
                    self.delivery_queue.qsize(),
                )
            async with slots:
                try:
                    await queued.deliver()
                except Exception:  # keep the lane alive, as the parent loop does.
                    _logger.warning("Codex child event handling failed", exc_info=True)

    async def drain(self, timeout: float | None = _CHILD_DELIVERY_DRAIN_TIMEOUT_SECONDS) -> None:
        """Deliver queued events, then stop the worker; ``None`` waits without a bound."""
        worker = self.delivery_worker
        if worker is None or worker.done():
            return
        self.delivery_queue.put_nowait(None)
        try:
            async with asyncio.timeout(timeout):
                await asyncio.shield(worker)
        except TimeoutError:
            # The unread sentinel offsets the dequeued event the cancel drops.
            _logger.warning(
                "Codex child delivery drain timed out: dropped=%d",
                self.delivery_queue.qsize(),
            )
            await self._stop_worker(worker)
        except asyncio.CancelledError:
            # The shield keeps a timeout from killing delivery mid-post; a
            # cancelled shutdown must still stop the worker before resources close.
            await self._stop_worker(worker)
            raise

    @staticmethod
    async def _stop_worker(worker: asyncio.Task[None]) -> None:
        """Cancel the lane worker and wait until it has finished."""
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker

    def accepts_event(self, method: str, params: _JsonObject) -> bool:
        turn_id = _terminal_turn_id_from_params(params) or _turn_id_from_payload(params)
        terminal_error = turn_id in self.state.surfaced_terminal_error_turns
        if method == "turn/started":
            if turn_id in self.terminal_turn_ids or terminal_error:
                return False
            self.active_turn_id = turn_id
            self.state.reasoning_stream_item_id = None
        elif method in {"turn/completed", "turn/failed"}:
            if turn_id is not None:
                if turn_id in self.terminal_turn_ids or self.active_turn_id not in {None, turn_id}:
                    return False
                self.terminal_turn_ids.add(turn_id)
                self.active_turn_id = None
        elif method == "error" and params.get("willRetry") is not True:
            if turn_id is not None and (
                turn_id in self.terminal_turn_ids or self.active_turn_id not in {None, turn_id}
            ):
                return False
            # The error handler retires deltas through its surfaced-error set.
            # The following turn boundary must still run completion cleanup.
        elif method in _CODEX_STREAMING_DELTA_METHODS:
            if turn_id is None or turn_id in self.terminal_turn_ids or terminal_error:
                return False
            # Subscription can miss turn/started. The first live delta can
            # establish that turn, but cannot revive a completed one.
            if self.active_turn_id is None:
                self.active_turn_id = turn_id
            return self.active_turn_id == turn_id
        return True


@dataclass(frozen=True)
class _CodexToolCall:
    """
    Normalized view of one completed Codex tool call.

    :param call_id: Codex item id reused as the Omnigent call id, e.g.
        ``"call_abc"``.
    :param name: Omnigent function-call name, e.g. ``"shell"``.
    :param arguments: Tool arguments dict, e.g. ``{"command": "pwd"}``.
    :param output: Tool result text rendered as the
        ``function_call_output``, e.g. ``"/repo\n"``.
    """

    call_id: str
    name: str
    arguments: _JsonObject
    output: str


@dataclass
class _PartialTextBuffer:
    """
    In-memory visible text collected from one streaming Codex item.

    :param item_type: Codex item type, e.g. ``"agentMessage"``.
    :param item_id: Codex item id, e.g. ``"item_abc123"``, or ``None``
        when a delta omitted it.
    :param parts: Ordered text fragments emitted for this item.
    """

    item_type: str
    item_id: str | None
    parts: list[str] = field(default_factory=list)

    def append(self, delta: str) -> None:
        """
        Append one text fragment to the item buffer.

        :param delta: Text fragment, e.g. ``"hel"``.
        :returns: None.
        """
        self.parts.append(delta)

    def text(self) -> str:
        """
        Return the concatenated item text.

        :returns: Joined text fragments.
        """
        return "".join(self.parts)


# Codex token totals as ``(input, cached input, output)``, in the order of
# ``_CUMULATIVE_TOKEN_KEYS``.
_UsageTotals = tuple[int, int, int]
# One usage frame as ``(turn id, totals)``.
_UsageFrame = tuple[str | None, _UsageTotals]
_NO_INHERITED_USAGE: _UsageTotals = (0, 0, 0)
_RECENT_USAGE_FRAMES_PER_THREAD = 64


@dataclass
class _CodexForwarderState:
    """
    Mutable state for one long-lived Codex forwarder connection.

    :param model: Latest known Codex model for this thread, e.g.
        ``"gpt-5.2-codex"``.
    :param posted_model: Last model already mirrored to Omnigent via an
        ``external_model_change`` post (the dedupe baseline). Seeded from
        the resume/startup model so the spawn default is not echoed back as
        a change; only a later in-TUI ``/model`` switch is mirrored. ``None``
        until seeded.
    :param developer_instructions: Last known value from config.toml.
        ``None`` is ambiguous — see :attr:`developer_instructions_known`.
    :param developer_instructions_known: ``True`` once a PRESENT/ABSENT
        read has been confirmed; ``False`` means never yet read (guards
        against sending ``null`` before the first successful config read).
    :param effort: Latest known Codex reasoning effort for this thread, e.g.
        ``"medium"``. ``None`` means Codex is using its model/default effort.
    :param posted_effort: Last reasoning effort already mirrored to Omnigent
        via ``external_reasoning_effort_change``. ``None`` is a valid mirrored
        value, so ``posted_effort_known`` tracks whether the baseline has been
        seeded.
    :param posted_effort_known: Whether ``posted_effort`` has been mirrored at
        least once. Without this, the initial ``None`` default would be
        indistinguishable from "not yet posted".
    :param last_config_effort: The config.toml ``model_reasoning_effort`` as of
        the last ``_refresh_effort_from_config`` read, so the refresh can tell
        an unchanged file from a rewritten one (an unchanged file must not roll
        back a live ``thread/settings/updated`` effort).
    :param last_config_effort_revision: File identity and modification time used
        to retry mirroring after a same-value config rewrite.
    :param collaboration_mode: Latest known Codex collaboration mode kind, e.g.
        ``"plan"`` or ``"default"``.
    :param posted_collaboration_mode: Last collaboration mode kind already
        mirrored to Omnigent via
        ``external_codex_collaboration_mode_change``.
    :param terminal_launch_args: Latest known Codex approval/sandbox launch args.
    :param posted_terminal_launch_args: Last mirrored permission launch args.
    :param parent_session_id: Omnigent parent session id, e.g.
        ``"conv_parent"``. Set by ``supervise_forwarder`` so collab-agent
        helpers can register child sessions without extra parameter
        threading.
    :param codex_client: Connected Codex app-server client. Set by
        ``supervise_forwarder`` so child backfill can issue
        ``thread/resume`` requests.
    :param subagents_by_thread: Maps Codex child thread ids to Omnigent child
        session ids, e.g. ``{"thread_child": "conv_child"}``.
    :param pending_child_threads: Codex child thread ids announced by
        ``thread/started`` but not yet mapped to AP child sessions,
        mapped to their spawning parent thread id when known, e.g.
        ``{"thread_child": "thread_parent"}``.
    :param subscribed_child_threads: Codex child thread ids whose backlog
        has been replayed for this connection, or whose backfill hit a
        non-retryable error this connection (guards against re-replay
        or a repeated doomed attempt if the same collab item is observed
        multiple times).
    :param child_turn_status_by_thread: Latest status from each child's own
        lifecycle or initial resume, which outranks conflicting collab snapshots.
    :param child_models: Model each Codex child thread runs, keyed by child
        thread id, e.g. ``{"thread_child": "gpt-5.5"}``. A child absent here is
        assumed to run the parent's ``model``.
    :param child_model_sources: Where each entry in ``child_models`` came from:
        ``"requested"``, ``"snapshot"`` or ``"started"``.
    :param lineage_checked_threads: Unregistered Codex thread ids already
        checked for descent from the forwarder's thread this connection, so
        each costs at most one lineage lookup.
    :param synced_item_keys: Stable item keys already posted to Omnigent this
        connection, e.g. ``{"thread_c:turn_c:item-1"}``. In-memory only;
        guards replay-vs-live overlap within one forwarder lifetime.
    :param surfaced_terminal_error_turns: Turn ids whose failure was already
        surfaced ahead of the turn boundary, by a standalone ``error``
        notification or a hook run that halted the prompt. Used to suppress a later
        terminal boundary for the same turn.
    :param safety_blocked_turns: Turn ids whose standalone ``error`` was a
        provider safety refusal, dropped from Codex history at their boundary.
    :param posted_user_turns: Turn ids whose ``userMessage`` has been
        posted to Omnigent this connection, e.g. ``{"turn_123"}``. Used to
        enforce user-before-assistant ordering: before posting a turn's
        assistant reply, the forwarder recovers and posts the turn's user
        message if the live stream missed it (see
        :func:`_ensure_user_message_posted`).
    :param user_message_copy_balance: Unmatched user-message copies of
        unfinished turns keyed by (thread, turn, content digest): positive
        counts live copies and negative counts resumed copies with positional
        ids such as ``item-1``.
    :param resume_echo_thread_ids: Threads whose resume snapshot is being
        replayed on a connection that also received its live notifications.
    :param partial_text_by_turn: Visible assistant/plan text fragments keyed
        by turn id, e.g. ``{"turn_123": [_PartialTextBuffer(...)]}``.
        Normal completed items remain the durable source of truth; this
        buffer is only consumed when Codex reports an interrupted turn with no
        completed item for the streamed text.
    :param _anon_item_counters: Per-(thread, turn) counters used to
        assign deterministic positional keys to items that lack a stable
        ``id`` field.
    :param completed_plan_text_by_turn: Completed proposed-plan text
        keyed by turn id.
    :param plan_thread_by_turn: Codex thread id keyed by plan turn id.
    :param prompted_plan_turns: Turn ids that already exposed the
        implementation prompt, either natively or through the Omnigent bridge.
    :param turn_diff_by_turn: Latest aggregated working-tree unified diff
        seen for a turn, keyed by turn id. Codex emits ``turn/diff/updated``
        repeatedly as edits land; only the newest diff is kept and it is
        flushed once at the terminal turn boundary (see
        :func:`_handle_turn_diff_updated` / :func:`_flush_turn_diff`).
    :param recent_usage_frames: Raw usage frames each thread most recently
        reported on this connection, e.g.
        ``{"thread_parent": deque([("turn_1", (5000, 4000, 100))])}``.
    :param usage_source_threads: Thread each Codex child was spawned from, per
        its ``thread/started``, e.g. ``{"thread_child": "thread_parent"}``.
        Other children, such as ``thread/fork`` side chats, fork the parent.
    :param child_usage_baselines: Token totals each Codex child thread inherited
        from the thread it was forked from, keyed by child thread id and
        subtracted from the child's posted usage. Zeros for a fresh child.
    :param child_usage_baseline_dir: Bridge directory that persists
        ``child_usage_baselines`` across forwarder restarts. ``None`` keeps
        them in memory only.
    :param goal_status: Codex goal status of the forwarder's own thread, e.g.
        ``"active"``. ``None`` when the thread has no goal.
    :param posted_background_work_running: Last ``external_background_work``
        value posted to Omnigent. ``None`` until the first post on this
        connection, so the first sync always reaches the server.
    :param background_work_unsupported: Whether the Omnigent server rejected
        ``external_background_work`` as an unknown event type, so later syncs
        skip the post.
    :param goal_updates: Goal notifications seen on this connection, so a goal
        read that one overtook does not overwrite the newer state.
    :param background_work_lock: Serializes flag posts, so an older post can
        never land after a newer one.
    :param goal_failure_awaits_turn: Whether a goal-limit failure went out with
        no turn to tie it to, so the next terminal boundary on the thread is
        absorbed instead of replacing it with idle.
    :param turn_failure_surfaced: Whether a failed status already went out for
        the current turn. A later thread-level failure for that turn is skipped.
    :param goal_stop_surfaced: Whether the goal's current limit stop has been
        reported, by its own failure or the turn's. A goal read on subscription
        records the status without it, so the stop's live notification still
        fails the session.
    :param background_terminals: Composer rows for the thread's running background
        terminals as last listed, e.g. ``[{"id": "1234", "command": "npm run dev"}]``.
        ``None`` until a listing succeeds on this connection, or when Codex cannot
        list them.
    :param posted_background_tasks: Last terminal list Omnigent accepted on this
        connection. ``None`` until the first post, and once a failed status edge
        has reached the server, which clears its tally, so the next sync sends
        the list again.
    :param background_tasks_unsupported: Whether the Omnigent server rejected a
        terminal list posted without the flag, as a server from before the list
        does, so later syncs post the flag only.
    :param background_terminals_supported: ``False`` once the Codex app-server
        rejects the terminal listing, so later turns do not ask again.
    :param background_terminal_poll: The task re-listing running background
        terminals after a turn, or ``None`` when none is due.
    :param goal_unknown: Whether the last goal read failed. Until a read or a
        goal notification succeeds, the flag may be set but is never cleared.
    :param forwarder_started_thread_id: Thread this forwarder started for a web
        clear-context plan answer, e.g. ``"thread_fresh"``. The terminal's TUI is
        still attached to the planning thread, so it is relaunched on this one.
    """

    model: str | None = None
    posted_model: str | None = None
    # The running thread's authoritative model, from ``thread/resume``, a live
    # ``thread/settings/updated`` or a config.toml rewrite; beats a stale re-read.
    settings_model: str | None = None
    # The config.toml model as of the last _refresh_model_from_config read,
    # so the refresh can tell an unchanged file from a rewritten one.
    last_config_model: str | None = None
    # Whether _refresh_model_from_config has read config.toml yet; its first read
    # is the launch's baseline, not a rewrite.
    config_model_read: bool = False
    developer_instructions: str | None = None
    developer_instructions_known: bool = False
    effort: str | None = None
    posted_effort: str | None = None
    posted_effort_known: bool = False
    # The config.toml effort as of the last _refresh_effort_from_config read,
    # so the refresh can tell an unchanged file from a rewritten one.
    last_config_effort: str | None = None
    last_config_effort_revision: tuple[int, int] | None = None
    collaboration_mode: str | None = None
    posted_collaboration_mode: str | None = None
    terminal_launch_args: list[str] | None = None
    posted_terminal_launch_args: list[str] | None = None
    approval_preset: str | None = None
    posted_approval_preset: str | None = None
    parent_session_id: str | None = None
    codex_client: CodexAppServerClient | None = None
    subagents_by_thread: dict[str, str] = field(default_factory=dict)
    # Child threads verified to be side chats of this parent at registration
    # (fork announcement, resume label validation or reattach lineage), so the
    # relay can attribute their messages without re-reading session metadata.
    side_chat_threads: set[str] = field(default_factory=set)
    pending_child_threads: dict[str, str | None] = field(default_factory=dict)
    subscribed_child_threads: set[str] = field(default_factory=set)
    child_turn_status_by_thread: dict[str, str] = field(default_factory=dict)
    child_models: dict[str, str] = field(default_factory=dict)
    child_model_sources: dict[str, _ChildModelSource] = field(default_factory=dict)
    lineage_checked_threads: set[str] = field(default_factory=set)
    child_streams: dict[str, _CodexChildStream] = field(default_factory=dict)
    child_delivery_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_CHILD_DELIVERY_CONCURRENCY)
    )
    synced_item_keys: set[str] = field(default_factory=set)
    surfaced_terminal_error_turns: set[str] = field(default_factory=set)
    safety_blocked_turns: set[str] = field(default_factory=set)
    posted_user_turns: set[str] = field(default_factory=set)
    user_message_copy_balance: dict[tuple[str, str, str], int] = field(default_factory=dict)
    resume_echo_thread_ids: set[str] = field(default_factory=set)
    posted_tool_calls: set[str] = field(default_factory=set)
    turns_awaiting_reply: set[str] = field(default_factory=set)
    # User shell commands whose input was mirrored at item start.
    started_user_shell_items: set[str] = field(default_factory=set)
    # Unfinished file changes by item id, as (item/started params, item with the latest patch).
    pending_file_changes: dict[str, tuple[_JsonObject, _JsonObject]] = field(default_factory=dict)
    # Turns whose user message a started tool call already tried to recover.
    user_message_recovery_turns: set[str] = field(default_factory=set)
    partial_text_by_turn: dict[str, list[_PartialTextBuffer]] = field(default_factory=dict)
    _anon_item_counters: dict[tuple[str, str], int] = field(default_factory=dict)
    completed_plan_text_by_turn: dict[str, str] = field(default_factory=dict)
    plan_thread_by_turn: dict[str, str] = field(default_factory=dict)
    prompted_plan_turns: set[str] = field(default_factory=set)
    # Last context-compaction status mirrored to Omnigent
    # (``"in_progress"`` / ``"completed"``), used to dedupe consecutive
    # identical posts when Codex signals completion via both a
    # ``contextCompaction`` item and a ``thread/compacted`` notification.
    compaction_status_posted: str | None = None
    # Whether the compaction item has already been persisted for the current
    # compaction boundary.  Reset to ``False`` when a new ``"in_progress"``
    # status is posted.
    compaction_item_persisted: bool = False
    # Codex reasoning item id whose live deltas are currently being mirrored.
    # When a delta arrives for a different item, it opens a new reasoning
    # block (``started=True`` → ``response.reasoning.started``). Reset at each
    # ``turn/started`` so the next turn's first reasoning delta opens a fresh
    # block. Reasoning is transient — it has no completed conversation item;
    # the block finalizes when the turn's assistant message arrives.
    reasoning_stream_item_id: str | None = None
    # Latest turn whose ``running`` edge this connection published, so a turn
    # whose ``turn/started`` was missed publishes it once from its first item.
    running_reported_turn_id: str | None = None
    turn_diff_by_turn: dict[str, str] = field(default_factory=dict)
    # Whether model output has already settled the synthesized MCP startup
    # round. The round is seeded once per forwarder connection (never on
    # thread rotation), so a settled round stays settled and later items
    # can skip re-reading the bridge file for the life of the session.
    mcp_startup_settled: bool = False
    recent_usage_frames: dict[str, deque[_UsageFrame]] = field(default_factory=dict)
    usage_source_threads: dict[str, str] = field(default_factory=dict)
    child_usage_baselines: dict[str, _UsageTotals] = field(default_factory=dict)
    child_usage_baseline_dir: Path | None = None
    goal_status: str | None = None
    posted_background_work_running: bool | None = None
    background_work_unsupported: bool = False
    goal_updates: int = 0
    background_work_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    goal_failure_awaits_turn: bool = False
    turn_failure_surfaced: bool = False
    goal_stop_surfaced: bool = False
    background_terminals: list[_JsonObject] | None = None
    posted_background_tasks: list[_JsonObject] | None = None
    background_tasks_unsupported: bool = False
    background_terminals_supported: bool = True
    background_terminal_poll: asyncio.Task[None] | None = None
    goal_unknown: bool = False
    forwarder_started_thread_id: str | None = None

    def __post_init__(self) -> None:
        """
        Load inherited child usage persisted by an earlier forwarder.

        :returns: None.
        """
        if self.child_usage_baseline_dir is not None:
            self.child_usage_baselines.update(
                read_child_usage_baselines(self.child_usage_baseline_dir)
            )

    def note_usage_frame(self, params: _JsonObject, parent_thread_id: str | None) -> None:
        """
        Record one Codex usage frame, deciding a new child thread's inherited usage.

        A forked thread starts with its source thread's totals (``thread/fork``,
        and ``spawn_agent`` forks before Codex 0.153). Its first frame either
        repeats a source frame, turn id included, or adds its own first request
        to a source total. Codex reports source totals before forking; a child
        whose source frame was not seen, e.g. across a restart, keeps its usage.
        Callers record frames before routing, so an unregistered child counts.

        :param params: Codex ``thread/tokenUsage/updated`` params.
        :param parent_thread_id: Current parent Codex thread id, e.g.
            ``"thread_parent"``. Its usage is never treated as inherited.
        :returns: None.
        """
        token_usage = params.get("tokenUsage")
        if not isinstance(token_usage, dict):
            return
        total = _usage_token_totals(token_usage.get("total"))
        thread_id = _thread_id_from_params(params)
        if total is None or thread_id is None:
            return
        turn_id = params.get("turnId")
        frame: _UsageFrame = (turn_id if isinstance(turn_id, str) else None, total)
        if thread_id != parent_thread_id and thread_id not in self.child_usage_baselines:
            source_thread_id = self.usage_source_threads.get(thread_id, parent_thread_id)
            source_frames = (
                self.recent_usage_frames.get(source_thread_id, ())
                if source_thread_id is not None
                else ()
            )
            baseline = _inherited_usage_baseline(
                frame, _usage_token_totals(token_usage.get("last")), source_frames
            )
            self.child_usage_baselines[thread_id] = baseline
            if self.child_usage_baseline_dir is not None:
                record_child_usage_baseline(self.child_usage_baseline_dir, thread_id, baseline)
        self.recent_usage_frames.setdefault(
            thread_id, deque(maxlen=_RECENT_USAGE_FRAMES_PER_THREAD)
        ).append(frame)

    def note_resume_response(self, response: CodexMessage) -> None:
        """
        Record thread settings returned by ``thread/resume``.

        :param response: Codex JSON-RPC response envelope.
        :returns: None.
        """
        result = response.get("result")
        if not isinstance(result, dict):
            return
        self._note_model_fields(result)
        self._note_approval_mode_fields(result)
        # The thread runs this model. A launch that pinned none keeps the user's
        # copied config.toml line, which Codex may not run (one its catalog does
        # not list), so only a later rewrite of that file outranks it.
        model = result.get("model")
        if isinstance(model, str) and model:
            self.settings_model = model
        # Do NOT seed ``posted_model`` here. Omnigent must learn the session's
        # ACTUAL model — including the spawn default — because the cost-budget
        # gate resolves the model as ``conv.model_override or spec.llm.model``,
        # and for codex the spawn model (read from ``config.toml`` / the
        # ``--model`` flag) is frequently NOT ``spec.llm.model``. If we seeded
        # the baseline to the spawn model, an unchanged session would never
        # post ``external_model_change``, ``model_override`` would stay
        # ``None``, and the gate would mis-resolve a cheap session as the
        # (possibly expensive/absent) spec model and wrongly DENY it. Leaving
        # ``posted_model`` ``None`` makes the first ``_sync_model_change``
        # mirror the real model; the dedupe still suppresses re-posts after.

    def note_thread_settings_updated(self, params: _JsonObject) -> None:
        """
        Record thread settings from a ``thread/settings/updated`` notification.

        :param params: Codex notification params.
        :returns: None.
        """
        settings = params.get("threadSettings")
        if isinstance(settings, dict):
            self._note_model_fields(settings)
            self._note_developer_instructions_fields(settings)
            self._note_effort_fields(settings)
            self._note_collaboration_mode_fields(settings)
            self._note_approval_mode_fields(settings)
            # Live thread settings are the running process's truth: remember
            # the model so a stale config.toml re-read at the next
            # turn/started cannot roll the mirror back (see
            # _refresh_model_from_config).
            model = settings.get("model")
            if isinstance(model, str) and model:
                self.settings_model = model

    def record_completed_plan(self, params: _JsonObject) -> None:
        """
        Remember a completed Codex proposed-plan item for its terminal prompt.

        :param params: Codex ``item/completed`` params.
        :returns: None.
        """
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "plan":
            return
        turn_id = _turn_id_from_payload(params)
        thread_id = params.get("threadId")
        text = item.get("text")
        if not (
            isinstance(turn_id, str)
            and turn_id
            and isinstance(thread_id, str)
            and thread_id
            and isinstance(text, str)
            and text.strip()
        ):
            return
        self.completed_plan_text_by_turn[turn_id] = text
        self.plan_thread_by_turn[turn_id] = thread_id

    def mark_prompted(self, turn_id: str) -> None:
        """
        Mark a plan turn as having exposed its implementation prompt.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: None.
        """
        self.prompted_plan_turns.add(turn_id)

    def plan_prompt_context(self, turn_id: str) -> tuple[str, str] | None:
        """
        Return plan text and thread id for a not-yet-prompted turn.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: ``(thread_id, plan_text)`` or ``None``.
        """
        if turn_id in self.prompted_plan_turns:
            return None
        plan_text = self.completed_plan_text_by_turn.get(turn_id)
        thread_id = self.plan_thread_by_turn.get(turn_id)
        if not plan_text or not thread_id:
            return None
        return thread_id, plan_text

    def session_for_child_thread(self, thread_id: str) -> str | None:
        """
        Return the Omnigent child session id for a known Codex child thread.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :returns: Omnigent child session id, e.g. ``"conv_child"``, or ``None``
            when the thread is unknown.
        """
        return self.subagents_by_thread.get(thread_id)

    def note_child_thread(self, thread_id: str, session_id: str) -> None:
        """
        Record the Omnigent child session id for a Codex child thread.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :param session_id: Omnigent child session id, e.g. ``"conv_child"``.
        :returns: None.
        """
        self.subagents_by_thread[thread_id] = session_id
        self.pending_child_threads.pop(thread_id, None)

    def note_side_chat_thread(self, thread_id: str) -> None:
        """
        Record a child thread as a verified side chat of this parent.

        Only callers that verified the side-chat classification (a fork
        announcement of this parent, resume's stored-label validation, or a
        reattached ephemeral fork) may call this; the relay attributes a
        mapped thread's ``sys_session_message`` to the side chat only when it
        is recorded here.

        :param thread_id: Codex child thread id, e.g. ``"thread_side"``.
        :returns: None.
        """
        self.side_chat_threads.add(thread_id)

    def side_chat_session_for_thread(self, thread_id: str) -> str | None:
        """
        Return the verified side-chat session running *thread_id*.

        :param thread_id: Codex child thread id, e.g. ``"thread_side"``.
        :returns: Omnigent child session id, e.g. ``"conv_side"``, or ``None``
            when the thread is unknown or not a verified side chat.
        """
        if thread_id not in self.side_chat_threads:
            return None
        return self.subagents_by_thread.get(thread_id)

    def note_child_model(
        self, thread_id: str, model: object, *, source: _ChildModelSource
    ) -> None:
        """
        Record the model a Codex child thread runs.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :param model: Model from ``source``, e.g. ``"gpt-5.5"``. Non-string or
            empty values are ignored.
        :param source: ``"started"`` for the child's ``thread/started``,
            ``"snapshot"`` for a ``thread/resume`` or ``thread/read`` result, or
            ``"requested"`` for its spawn item. A weaker source never replaces
            the model, and no source replaces one a live
            ``thread/settings/updated`` set.
        :returns: None.
        """
        if not isinstance(model, str) or not model:
            return
        recorded = self.child_model_sources.get(thread_id)
        if recorded is not None and (
            _CHILD_MODEL_SOURCE_RANK[source] < _CHILD_MODEL_SOURCE_RANK[recorded]
        ):
            return
        stream = self.child_streams.get(thread_id)
        if stream is not None and stream.state.settings_model:
            return
        self.child_models[thread_id] = model
        self.child_model_sources[thread_id] = source
        if stream is not None:
            stream.state.model = model

    def child_model(self, thread_id: str) -> str | None:
        """Return a child's own model, else the parent's model it inherits by default."""
        return self.child_models.get(thread_id, self.model)

    def child_stream(
        self, client: httpx.AsyncClient, thread_id: str, session_id: str
    ) -> _CodexChildStream:
        """Share one child's live/replayed item state without sharing parent control state."""
        stream = self.child_streams.get(thread_id)
        if stream is None:
            stream = _CodexChildStream(
                state=_CodexForwarderState(
                    model=self.child_model(thread_id),
                    codex_client=self.codex_client,
                ),
                delta_coalescer=_OutputTextDeltaCoalescer(client, session_id),
            )
            self.child_streams[thread_id] = stream
        return stream

    def enqueue_child_event(
        self,
        client: httpx.AsyncClient,
        event: CodexMessage,
        deliver: Callable[[], Awaitable[None]],
        parent_thread_id: str | None,
    ) -> bool:
        """
        Hand a registered child's notification to that child's ordered lane.

        Usage frames are recorded here, in connection order, because a child's
        inherited baseline depends on frames other lanes have not delivered yet.

        :param client: HTTP client the child's coalescer posts through.
        :param event: Codex app-server notification envelope.
        :param deliver: Handles ``event`` with its usage frame already recorded.
        :param parent_thread_id: Current parent Codex thread id.
        :returns: ``True`` when queued; ``False`` when the caller must handle
            it inline (parent, unregistered, or child-registration events).
        """
        method = event.get("method")
        params = event.get("params")
        if method == "thread/started" or not isinstance(params, dict):
            return False
        item = params.get("item")
        if isinstance(item, dict) and item.get("type") in _CODEX_CHILD_REGISTRATION_ITEM_TYPES:
            return False
        thread_id = _thread_id_from_params(params)
        session_id = self.session_for_child_thread(thread_id) if thread_id is not None else None
        if thread_id is None or session_id is None:
            return False
        if method == "thread/tokenUsage/updated":
            self.note_usage_frame(params, parent_thread_id)
        queued = _QueuedChildEvent(deliver=deliver, enqueued_at=asyncio.get_running_loop().time())
        self.child_stream(client, thread_id, session_id).enqueue(queued, self.child_delivery_slots)
        return True

    async def settle_child_lanes(self) -> None:
        """Deliver every queued child event before the parent's resources are replaced."""
        await asyncio.gather(
            *(stream.drain(timeout=None) for stream in self.child_streams.values())
        )

    async def close_child_streams(self) -> None:
        """Drain child output while the forwarder's HTTP client is still open."""
        try:
            await asyncio.gather(*(stream.drain() for stream in self.child_streams.values()))
        finally:
            await asyncio.gather(
                *(stream.delta_coalescer.close() for stream in self.child_streams.values())
            )
            self.child_streams.clear()

    def note_parent_rotation(self, session_id: str) -> None:
        """
        Record that the forwarder moved to a new parent AP session.

        :param session_id: New parent AP session id, e.g.
            ``"conv_new_parent"``.
        :returns: None.
        """
        self.parent_session_id = session_id
        self.pending_child_threads.clear()
        self.lineage_checked_threads.clear()
        # The new thread has its own goal and terminals, read when it is
        # subscribed. Its sidebar flag is unknown until that sync posts it, and
        # a read still in flight for the old thread must not land on the new one.
        self.cancel_background_terminal_poll()
        self.goal_status = None
        self.goal_updates += 1
        self.goal_unknown = False
        self.background_terminals = None
        self.posted_background_work_running = None
        self.posted_background_tasks = None
        self.goal_failure_awaits_turn = False
        self.turn_failure_surfaced = False
        self.goal_stop_surfaced = False

    @property
    def has_background_terminals(self) -> bool:
        """Whether the last listing found a background terminal still running."""
        return bool(self.background_terminals)

    async def forget_posted_terminals(self) -> None:
        """
        Make the next sync send the terminal list again.

        Call once a failed status edge has reached the server, which clears its
        background-task tally. Taking the lock waits out a list post still in
        flight, so its answer cannot record the list as stored afterwards.
        """
        async with self.background_work_lock:
            self.posted_background_tasks = None

    def background_work_running(self) -> bool:
        """
        Return whether work on the forwarder's thread keeps the session working.

        :returns: ``True`` while the thread's goal is active, so Codex keeps
            starting its turns between the ones that end, or while a background
            terminal of the thread is still running.
        """
        return self.goal_status == "active" or self.has_background_terminals

    def cancel_background_terminal_poll(self) -> None:
        """Stop re-listing background terminals, e.g. when a turn starts."""
        if self.background_terminal_poll is not None:
            self.background_terminal_poll.cancel()
            self.background_terminal_poll = None

    def note_pending_child_thread(
        self,
        thread_id: str,
        parent_thread_id: str | None,
    ) -> None:
        """
        Record a Codex child thread before its AP child session exists.

        :param thread_id: Codex child thread id announced by
            ``thread/started``, e.g. ``"thread_child"``.
        :param parent_thread_id: Codex parent thread id recorded in
            ``source.subAgent.thread_spawn.parent_thread_id``, e.g.
            ``"thread_parent"``. ``None`` when Codex omitted it.
        :returns: None.
        """
        if parent_thread_id is not None:
            self.usage_source_threads[thread_id] = parent_thread_id
        if thread_id not in self.subagents_by_thread:
            self.pending_child_threads[thread_id] = parent_thread_id

    def is_pending_child_thread(
        self,
        thread_id: str,
        parent_thread_id: str | None,
    ) -> bool:
        """
        Return whether a thread is an announced-but-unregistered child.

        :param thread_id: Codex thread id, e.g. ``"thread_child"``.
        :param parent_thread_id: Active parent thread id to match, e.g.
            ``"thread_parent"``.
        :returns: ``True`` when the thread was proven to be a child
            by ``source.subAgent.thread_spawn`` metadata but has no AP
            child session mapping yet, and the recorded parent matches.
        """
        recorded_parent_thread_id = self.pending_child_threads.get(thread_id)
        if recorded_parent_thread_id is None:
            return thread_id in self.pending_child_threads
        return recorded_parent_thread_id == parent_thread_id

    def needs_child_thread_backfill(self, thread_id: str) -> bool:
        """
        Return whether a child thread's backlog should be replayed.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :returns: ``True`` until the child has been subscribed this connection.
        """
        return thread_id not in self.subscribed_child_threads

    def note_child_thread_subscribed(self, thread_id: str) -> None:
        """
        Record that a child thread's backlog was replayed this connection.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :returns: None.
        """
        self.subscribed_child_threads.add(thread_id)

    def note_child_turn_status(self, thread_id: str, status: str) -> None:
        """
        Record the status a child thread's own lifecycle most recently produced.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :param status: Omnigent status literal, e.g. ``"running"`` or ``"idle"``.
        :returns: None.
        """
        self.child_turn_status_by_thread[thread_id] = status

    def seed_child_turn_status(self, thread_id: str, status: str) -> None:
        """
        Record a backfilled status unless the child's live lifecycle already spoke.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :param status: Omnigent status literal from the child's resume payload.
        :returns: None.
        """
        self.child_turn_status_by_thread.setdefault(thread_id, status)

    def child_turn_status(self, thread_id: str) -> str | None:
        """
        Return the status a child's own lifecycle last reported.

        :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
        :returns: Omnigent status literal, or ``None`` when nothing was observed.
        """
        return self.child_turn_status_by_thread.get(thread_id)

    def note_user_message_posted(self, turn_id: str) -> None:
        """
        Record that a turn's user message has been posted to AP.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: None.
        """
        self.posted_user_turns.add(turn_id)

    def has_posted_user_message(self, turn_id: str) -> bool:
        """
        Return whether a turn's user message was already posted to AP.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: ``True`` when the turn's user message has been posted.
        """
        return turn_id in self.posted_user_turns

    def pair_user_message_copy(self, key: tuple[str, str, str], *, resumed: bool) -> bool:
        """
        Match a user-message copy against the other delivery of the same input.

        Codex identifies an in-progress turn's resumed user input by position
        and its live notification by a native id, so the copies share only
        their thread, turn and content. A live copy matches a resumed copy
        only while that thread's echoing replay registered it.

        :param key: ``(thread_id, turn_id, content_digest)`` for the copy.
        :param resumed: Whether the copy came from a resume snapshot.
        :returns: ``True`` when the copy duplicates an unmatched copy.
        """
        balance = self.user_message_copy_balance.get(key, 0)
        step = -1 if resumed else 1
        duplicate = balance * step < 0
        if duplicate or not resumed or key[0] in self.resume_echo_thread_ids:
            if balance + step:
                self.user_message_copy_balance[key] = balance + step
            else:
                self.user_message_copy_balance.pop(key, None)
        return duplicate

    def forget_user_message_copies(self, turn_id: str) -> None:
        """
        Drop unmatched user-message copies once their turn ends.

        Resume snapshots give positional ids only to in-progress turns, so a
        finished turn's copies can no longer pair.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: None.
        """
        for key in [key for key in self.user_message_copy_balance if key[1] == turn_id]:
            del self.user_message_copy_balance[key]

    def note_tool_call_posted(self, call_id: str) -> None:
        """Record that a command's live function-call item was posted."""
        self.posted_tool_calls.add(call_id)

    def take_posted_tool_call(self, call_id: str) -> bool:
        """Consume a function call posted before command completion."""
        if call_id not in self.posted_tool_calls:
            return False
        self.posted_tool_calls.remove(call_id)
        return True

    def record_partial_text_delta(
        self,
        *,
        turn_id: str,
        item_type: str,
        item_id: str | None,
        delta: str,
    ) -> None:
        """
        Remember one visible text delta for possible interrupted-turn durability.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :param item_type: Codex item type, e.g. ``"agentMessage"``.
        :param item_id: Codex item id, e.g. ``"item_abc123"``, or
            ``None`` when omitted.
        :param delta: Text fragment, e.g. ``"hel"``.
        :returns: None.
        """
        buffers = self.partial_text_by_turn.setdefault(turn_id, [])
        for buffer in buffers:
            if buffer.item_type == item_type and buffer.item_id == item_id:
                buffer.append(delta)
                return
        buffer = _PartialTextBuffer(item_type=item_type, item_id=item_id)
        buffer.append(delta)
        buffers.append(buffer)

    def discard_partial_text_item(
        self,
        *,
        turn_id: str,
        item_type: str,
        item_id: str | None,
    ) -> None:
        """
        Drop buffered deltas for an item whose completed record was observed.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :param item_type: Codex item type, e.g. ``"agentMessage"``.
        :param item_id: Codex item id, e.g. ``"item_abc123"``, or
            ``None`` when omitted.
        :returns: None.
        """
        buffers = self.partial_text_by_turn.get(turn_id)
        if not buffers:
            return
        remaining = [
            buffer
            for buffer in buffers
            if not (buffer.item_type == item_type and buffer.item_id == item_id)
        ]
        if remaining:
            self.partial_text_by_turn[turn_id] = remaining
        else:
            self.partial_text_by_turn.pop(turn_id, None)

    def consume_partial_text_for_turn(self, turn_id: str) -> list[_PartialTextBuffer]:
        """
        Remove and return buffered visible text for one turn.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: Ordered partial-text buffers for the turn.
        """
        return self.partial_text_by_turn.pop(turn_id, [])

    def note_turn_diff(self, turn_id: str, diff: str) -> None:
        """
        Record the latest aggregated working-tree diff for a turn.

        Codex emits ``turn/diff/updated`` repeatedly as a turn's edits
        accumulate, each carrying the full diff so far. Only the newest
        diff is retained; an empty diff clears any stored value so a turn
        whose edits were reverted does not flush a stale diff.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :param diff: Aggregated unified diff for the turn so far.
        :returns: None.
        """
        if diff:
            self.turn_diff_by_turn[turn_id] = diff
        else:
            self.turn_diff_by_turn.pop(turn_id, None)

    def consume_turn_diff(self, turn_id: str) -> str | None:
        """
        Remove and return the stored aggregated diff for one turn.

        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: The newest aggregated diff for the turn, or ``None`` when
            none was recorded.
        """
        return self.turn_diff_by_turn.pop(turn_id, None)

    def claim_item_key(self, item_key: str) -> bool:
        """
        Claim a transcript item key for Omnigent posting.

        Returns ``True`` when the caller should post the item. Returns
        ``False`` when the key was already posted this connection, so the
        caller should skip it and avoid a duplicate write.

        :param item_key: Stable dedup key, e.g.
            ``"thread_c:turn_c:item-1"``.
        :returns: ``True`` when the item should be posted.
        """
        if item_key in self.synced_item_keys:
            _logger.info("Codex forwarder skipped duplicate item: key=%s", item_key)
            return False
        self.synced_item_keys.add(item_key)
        return True

    def peek_anon_item_key(self, thread_id: str, turn_id: str) -> str:
        """
        Return the current positional key for an anonymous (no-id) item.

        Reads but does NOT advance the counter. Use ``advance_anon_counter``
        after a successful ``claim_item_key`` to mark the slot consumed.
        Two calls without an intervening advance return the same key, which
        is what dedup requires: replay and live deliveries of the same
        anonymous item must produce the same key so the second delivery
        is correctly dropped.

        :param thread_id: Codex thread id, e.g. ``"thread_123"``.
        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: Positional dedup key, e.g.
            ``"thread_123:turn_123:anon-0"``.
        """
        scope = (thread_id, turn_id)
        idx = self._anon_item_counters.get(scope, 0)
        return f"{thread_id}:{turn_id}:anon-{idx}"

    def advance_anon_counter(self, thread_id: str, turn_id: str) -> None:
        """
        Advance the anonymous item counter for a (thread, turn) scope.

        Called after ``claim_item_key`` succeeds for an anonymous item so
        the next anonymous item in the same turn gets a fresh key.

        :param thread_id: Codex thread id, e.g. ``"thread_123"``.
        :param turn_id: Codex turn id, e.g. ``"turn_123"``.
        :returns: None.
        """
        scope = (thread_id, turn_id)
        self._anon_item_counters[scope] = self._anon_item_counters.get(scope, 0) + 1

    def _note_model_fields(self, payload: _JsonObject) -> None:
        """
        Record model from a Codex settings-like payload.

        :param payload: Payload with ``model``.
        :returns: None.
        """
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.model = model

    def _note_developer_instructions_fields(self, payload: _JsonObject) -> None:
        """
        Record ``developer_instructions`` from a Codex settings-like payload.

        :param payload: Settings payload; checks both flat and nested
            ``collaborationMode.settings.developer_instructions`` shapes.
        """
        # Bare truthiness on a whitespace-only string is True, which broke
        # this two ways: (1) a whitespace-only FLAT value would short-circuit
        # the nested-shape check below even though it carries no real
        # content, hiding a genuine nested value; (2) a whitespace-only
        # value (flat or nested) would be stored and marked confirmed —
        # the same malformed-shape class the config.toml tri-state reader
        # already treats as UNREADABLE (not a real read), not PRESENT.
        # ``.strip()`` everywhere below matches that contract.
        instructions = payload.get("developer_instructions")
        if not (isinstance(instructions, str) and instructions.strip()):
            raw_mode = payload.get("collaborationMode")
            if not isinstance(raw_mode, dict):
                raw_mode = payload.get("collaboration_mode")
            if isinstance(raw_mode, dict):
                nested_settings = raw_mode.get("settings")
                if isinstance(nested_settings, dict):
                    instructions = nested_settings.get("developer_instructions")
        if isinstance(instructions, str) and instructions.strip():
            self.developer_instructions = instructions
            self.developer_instructions_known = True

    def _note_effort_fields(self, payload: _JsonObject) -> None:
        """
        Record reasoning effort from a Codex settings-like payload.

        App-server's public ``ThreadSettings`` wire field is ``effort``. The
        other two names are accepted because upstream docs and lower-level
        snapshots use ``reasoningEffort`` / ``reasoning_effort`` when referring
        to the same concept.

        :param payload: Settings payload with ``effort`` or an equivalent
            reasoning-effort key, e.g. ``{"effort": "medium"}``.
        :returns: None.
        """
        for key in ("effort", "reasoningEffort", "reasoning_effort"):
            if key not in payload:
                continue
            effort = payload[key]
            if effort is None or (isinstance(effort, str) and effort):
                self.effort = effort
            return

    def _note_collaboration_mode_fields(self, payload: _JsonObject) -> None:
        """
        Record Codex collaboration mode from a settings-like payload.

        :param payload: Settings payload with ``collaborationMode``, e.g.
            ``{"collaborationMode": {"mode": "plan", "settings": {...}}}``.
        :returns: None.
        """
        raw_mode = payload.get("collaborationMode")
        if not isinstance(raw_mode, dict):
            raw_mode = payload.get("collaboration_mode")
        if not isinstance(raw_mode, dict):
            return
        mode = raw_mode.get("mode")
        if isinstance(mode, str) and mode:
            self.collaboration_mode = mode

    def _note_approval_mode_fields(self, payload: _JsonObject) -> None:
        """Record Codex approval/sandbox settings as launch args + a runtime preset."""
        args = _codex_terminal_launch_args_from_settings(payload)
        if args is not None:
            self.terminal_launch_args = args
        # Also resolve the /permissions preset for the web read-back label. A
        # payload that maps to no preset (e.g. a custom permission profile) has no
        # preset value to show, so the last-known one stays put — the picker keeps
        # its prior value rather than blanking. Known limitation for custom profiles.
        preset = codex_permission_preset_from_thread_settings(payload)
        if preset is not None:
            self.approval_preset = preset


@dataclass(frozen=True)
class _CodexTerminalError:
    """
    A turn-level failure surfaced from a Codex turn.

    Produced by :func:`_terminal_error_from_turn` from ``turn.error`` or an
    ``error`` ThreadItem. Forces the turn's Omnigent status to ``failed`` and
    lets :func:`_post_turn_status_edge` surface the reason (and a re-auth hint
    for auth-classified errors).

    :param message: Human-readable error text, e.g.
        ``"401 Unauthorized: ChatGPT login expired"``.
    :param kind: Classification: ``"auth"``, ``"safety"``, or ``"generic"``.
    """

    message: str
    kind: str

    @property
    def is_auth(self) -> bool:
        """:returns: ``True`` when the error was classified as auth-related."""
        return self.kind == _CODEX_ERROR_KIND_AUTH

    @property
    def is_safety_block(self) -> bool:
        """:returns: ``True`` when the provider's safety systems refused the turn."""
        return self.kind == _CODEX_ERROR_KIND_SAFETY


def _classify_codex_error(error: _JsonObject, message: str) -> str:
    """
    Classify a Codex ``turn.error`` / ``error`` item as auth, safety, or generic.

    Prefers the structured ``codexErrorInfo`` (an ``unauthorized`` variant,
    case-insensitive, or an httpStatusCode of 401/403); falls back to a
    standalone 401/403 token or :data:`_CODEX_AUTH_ERROR_FRAGMENTS` in the
    message for versions/shapes that omit it, unless the message is a 429.

    Budget/quota exhaustion and IP access list refusals are checked first: the
    AI gateway returns HTTP 403 for both, which the auth checks below would
    otherwise misclassify. So is a failed model provider token command, which
    ``codex login`` cannot renew.

    :param error: The ``turn.error`` object.
    :param message: Its already-extracted message text.
    :returns: :data:`_CODEX_ERROR_KIND_AUTH`, :data:`_CODEX_ERROR_KIND_SAFETY`,
        or :data:`_CODEX_ERROR_KIND_GENERIC`.
    """
    lowered = message.lower()
    if _CODEX_SAFETY_BLOCK_FRAGMENT in lowered:
        return _CODEX_ERROR_KIND_SAFETY
    if any(
        fragment in lowered
        for fragment in (*_CODEX_BUDGET_EXHAUSTED_FRAGMENTS, *_CODEX_IP_ACCESS_LIST_FRAGMENTS)
    ) or is_codex_provider_auth_failure(message):
        return _CODEX_ERROR_KIND_GENERIC
    info = error.get("codexErrorInfo")
    variant: str | None = None
    http_status: object = None
    if isinstance(info, str):
        variant = info
    elif isinstance(info, dict):
        variant = info.get("type") or info.get("kind") or info.get("variant")
        http_status = info.get("httpStatusCode")
    variant_is_auth = variant is not None and variant.lower() in _CODEX_AUTH_ERROR_INFO
    if variant_is_auth or http_status in _CODEX_AUTH_HTTP_STATUS:
        return _CODEX_ERROR_KIND_AUTH
    if _CODEX_RATE_LIMIT_ERROR.search(lowered):
        return _CODEX_ERROR_KIND_GENERIC
    if _CODEX_AUTH_HTTP_STATUS_TOKEN.search(lowered) or any(
        fragment in lowered for fragment in _CODEX_AUTH_ERROR_FRAGMENTS
    ):
        return _CODEX_ERROR_KIND_AUTH
    return _CODEX_ERROR_KIND_GENERIC


def _error_payload_message(payload: _JsonObject) -> str:
    """
    Extract a non-empty message from a Codex ``turn.error`` or ``error`` item.

    Both shapes have surfaced the text under a few keys across app-server
    versions; reads the first non-empty one, falling back to a stable string
    so the surfaced error is never blank.

    :param payload: A ``turn.error`` object or an ``error`` ThreadItem.
    :returns: Non-empty error text.
    """
    for key in ("message", "error", "text", "detail"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Codex turn ended with an unspecified error."


def _codex_terminal_launch_args_from_settings(payload: _JsonObject) -> list[str] | None:
    """Convert Codex thread settings into persisted terminal launch args."""
    active_profile = payload.get("activePermissionProfile")
    if active_profile is None:
        active_profile = payload.get("active_permission_profile")
    reviewer = payload.get("approvalsReviewer")
    if reviewer is None:
        reviewer = payload.get("approvals_reviewer")
    approval_policy = payload.get("approvalPolicy")
    if approval_policy is None:
        approval_policy = payload.get("approval_policy")
    if not isinstance(approval_policy, str) or approval_policy not in {
        "never",
        "on-failure",
        "on-request",
        "untrusted",
    }:
        return None

    args: list[str] = []
    if isinstance(active_profile, dict) and isinstance(active_profile.get("id"), str):
        args.extend(
            [
                "-c",
                f"default_permissions={json.dumps(active_profile['id'])}",
                "-c",
                f"approval_policy={json.dumps(approval_policy)}",
            ]
        )
    else:
        sandbox_policy = payload.get("sandboxPolicy")
        if sandbox_policy is None:
            sandbox_policy = payload.get("sandbox_policy")
        if not isinstance(sandbox_policy, dict):
            return None
        sandbox_mode = sandbox_policy.get("type")
        if not isinstance(sandbox_mode, str) or sandbox_mode not in {
            "read-only",
            "workspace-write",
            "danger-full-access",
        }:
            return None
        if approval_policy != "on-request" or sandbox_mode != "workspace-write":
            args.extend(["--sandbox", sandbox_mode, "--ask-for-approval", approval_policy])

    if isinstance(reviewer, str) and reviewer in {"user", "auto_review", "guardian_subagent"}:
        args.extend(["-c", f"approvals_reviewer={json.dumps(reviewer)}"])
    return args


def _error_item_from_turn(turn: _JsonObject) -> _JsonObject | None:
    """
    Return the first ``error`` ThreadItem in ``turn.items``, if any.

    :param turn: A Codex turn object.
    :returns: The first item whose ``type`` is :data:`_CODEX_ERROR_ITEM_TYPE`,
        or ``None``.
    """
    items = turn.get("items")
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get("type") == _CODEX_ERROR_ITEM_TYPE:
            return item
    return None


def _terminal_error_from_turn(params: _JsonObject) -> _CodexTerminalError | None:
    """
    Return the turn-level failure carried by a Codex turn, if any.

    Prefers ``turn.error`` (the protocol's ``TurnError`` on a failed turn) and
    falls back to an ``error`` ThreadItem in ``turn.items`` — both shapes exist
    in the app-server type system and the wire shape varies by version. Single
    source of truth reused by the live terminal edge and the ``thread/resume``
    parity path.

    :param params: Codex turn params, e.g. a ``turn/completed`` payload or a
        single ``thread/resume`` turn wrapped as ``{"turn": <turn>}``.
    :returns: The classified terminal error, or ``None`` when the turn did not
        fail.
    """
    turn = params.get("turn")
    if not isinstance(turn, dict):
        return None
    payload = turn.get("error")
    if not isinstance(payload, dict):
        payload = _error_item_from_turn(turn)
    if payload is None:
        return None
    message = _error_payload_message(payload)
    return _CodexTerminalError(message=message, kind=_classify_codex_error(payload, message))


def _terminal_error_from_notification(params: _JsonObject) -> _CodexTerminalError | None:
    """Return the failure carried by Codex's standalone ``error`` notification."""
    payload = params.get("error")
    if not isinstance(payload, dict):
        return None
    message = _error_payload_message(payload)
    return _CodexTerminalError(message=message, kind=_classify_codex_error(payload, message))


def _hook_run_from_params(params: _JsonObject) -> _JsonObject:
    """
    Return the ``run`` summary of a Codex ``hook/started`` / ``hook/completed`` event.

    :param params: Codex hook notification params.
    :returns: The run object, or an empty dict when it is missing or malformed.
    """
    run = params.get("run")
    return run if isinstance(run, dict) else {}


def _terminal_error_from_hook_run(
    run: _JsonObject, *, bridge_dir: Path | None, session_id: str
) -> _CodexTerminalError | None:
    """
    Return the failure carried by a ``hook/completed`` run that halted the prompt.

    Codex runs ``userPromptSubmit`` hooks before the model call. A run that ends
    ``blocked`` or ``stopped`` ends the turn with zero items and a clean
    ``turn/completed``, so this notification is the only carrier of the reason
    the TUI prints as "Blocked by hook" plus the hook's output. Other hook
    events and statuses leave the turn running and yield ``None``, as does
    Smart Routing's own block: the runner records the replay it owes before
    the route-turn hook blocks and clears it once the replay lands, and the
    hook attaches a fixed-shape reason, so a run carrying only that reason
    while this session's replay is pending is the handoff, and the ordinary
    ``turn/completed`` boundary must stay in charge. The session's routing
    marker is not consulted: it outlives the replay, so it cannot tell a
    handoff from a later rejection that happens to use the same words.

    :param run: The ``run`` summary of a ``hook/completed`` event, from
        :func:`_hook_run_from_params`.
    :param bridge_dir: Native Codex bridge directory holding the replay record, or
        ``None`` for a child thread, whose prompts Smart Routing does not replay.
    :param session_id: Omnigent session the replay record must name.
    :returns: Generic-classified error naming the outcome, the hook's output
        text, and the hook file, or ``None`` when the run did not halt the prompt.
    """
    if run.get("eventName") != _CODEX_PROMPT_SUBMIT_HOOK_EVENT:
        return None
    status = run.get("status")
    label = _CODEX_HALTED_PROMPT_HOOK_LABELS.get(status) if isinstance(status, str) else None
    if label is None:
        return None
    entries = run.get("entries")
    texts = [
        entry["text"].strip()
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
        and entry.get("kind") != _CODEX_HOOK_CONTEXT_ENTRY_KIND
        and isinstance(entry.get("text"), str)
        and entry["text"].strip()
    ]
    if (
        texts
        and all(is_routed_prompt_block_reason(text) for text in texts)
        and bridge_dir is not None
        and pending_replay_owed(bridge_dir, session_id)
    ):
        return None
    detail = "\n".join(texts)
    message = f"{label}: {detail}" if detail else label
    source_path = run.get("sourcePath")
    if isinstance(source_path, str) and source_path:
        message = f"{message}\nHook: {source_path}"
    return _CodexTerminalError(message=message, kind=_CODEX_ERROR_KIND_GENERIC)


@dataclass(frozen=True)
class _CodexTurnStatusEdge:
    """
    Omnigent session-status edge derived from Codex turn lifecycle state.

    :param status: Omnigent session status, e.g. ``"running"`` or ``"idle"``.
    :param turn_id: Codex turn id that caused the edge, e.g.
        ``"turn_abc123"``.
    :param source: Lifecycle source that produced the edge, e.g.
        ``"turn/started"``.
    :param error: Turn-level error forcing this edge to ``failed``,
        or ``None`` for ordinary lifecycle edges. Surfaced as the status
        output by :func:`_post_turn_status_edge`.
    :param compaction_model: Previous model a failed pre-turn compaction
        ran on, e.g. ``"system.ai.gpt-6-astra"``; ``None`` unless it differs
        from *selected_model*.
    :param selected_model: Model the thread had selected when that
        compaction failed, e.g. ``"system.ai.gpt-6-1-sol"``.
    """

    status: str
    turn_id: str | None
    source: str
    error: _CodexTerminalError | None = None
    compaction_model: str | None = None
    selected_model: str | None = None


@dataclass(frozen=True)
class _PreparedTerminalTurn:
    """Terminal control-state result retained while output delivery drains."""

    handled: bool
    edge: _CodexTurnStatusEdge | None


# Codex ``item/completed`` item types that represent a tool call.
# Each maps to a builder that extracts a normalized :class:`_CodexToolCall`.
# ``_TOOL_ITEM_BUILDERS`` is populated after the builders are defined.
_ToolItemBuilder = Callable[[str, _JsonObject], "_CodexToolCall | None"]


@dataclass(frozen=True)
class _DeltaChunk:
    """
    One queued transient delta with optional stream identity.

    :param message_id: Stable native message stream id, e.g.
        ``"codex:thread_123:turn_123:agentMessage:item_agent"``, or
        ``None`` for generic unscoped deltas.
    :param delta: Text fragment, e.g. ``"hel"``.
    :param tool_call_id: Codex command item id when this is a live
        command-output chunk, otherwise ``None``.
    :param reasoning_started: Whether this chunk opens a reasoning block,
        or ``None`` when this is not a reasoning delta.
    """

    message_id: str | None
    delta: str
    tool_call_id: str | None = None
    reasoning_started: bool | None = None


def _resolve_marker(done: asyncio.Future[None]) -> None:
    """
    Complete a queue marker's future unless a cancelled caller already settled it.

    An unguarded ``set_result`` on an already-cancelled future raises
    ``InvalidStateError``, which kills the worker; ``_ensure_worker`` only replaces a
    ``None`` task, so the dead one is never restarted and every later flush hangs.

    :param done: Future the caller is waiting on.
    :returns: None.
    """
    if not done.done():
        done.set_result(None)


@dataclass(frozen=True)
class _DeltaFlushBarrier:
    """
    Queue marker that asks the delta worker to flush buffered text.

    :param done: Future completed after all preceding buffered deltas
        have been posted to AP.
    """

    done: asyncio.Future[None]


@dataclass(frozen=True)
class _DeltaFlushStop:
    """
    Queue marker that asks the delta worker to flush and exit.

    :param done: Future completed after the worker has flushed all
        buffered deltas and stopped.
    """

    done: asyncio.Future[None]


class _OutputTextDeltaCoalescer:
    """
    Coalesce high-frequency Codex text, reasoning, and command-output deltas.

    Codex can emit many tiny transient notifications.
    Posting each one through Omnigent as an awaited HTTP request makes the
    forwarder drain behind Codex. This worker keeps event ingestion
    cheap while preserving the order of flushed text relative to
    explicit flush barriers.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param flush_interval_seconds: Maximum time to hold the first
        buffered delta before posting it.
    :param flush_char_threshold: Maximum buffered character count before
        posting immediately.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        *,
        flush_interval_seconds: float = _DELTA_FLUSH_INTERVAL_SECONDS,
        flush_char_threshold: int = _DELTA_FLUSH_CHAR_THRESHOLD,
    ) -> None:
        """
        Initialize the coalescer.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param flush_interval_seconds: Maximum buffering delay in
            seconds, e.g. ``0.2``.
        :param flush_char_threshold: Character threshold that triggers
            an immediate flush, e.g. ``8192``.
        """
        self._client = client
        self._session_id = session_id
        self._flush_interval_seconds = flush_interval_seconds
        self._flush_char_threshold = flush_char_threshold
        self._queue: asyncio.Queue[_DeltaChunk | _DeltaFlushBarrier | _DeltaFlushStop] = (
            asyncio.Queue()
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._next_index_by_message_id: dict[str, int] = {}
        self._queued_chars = 0
        self._dropping_until_barrier = False

    async def append(self, delta: str, *, message_id: str | None = None) -> None:
        """
        Queue one assistant text delta for coalesced delivery.

        :param delta: Assistant text fragment, e.g. ``"hel"``.
        :param message_id: Optional stable native message stream id,
            e.g. ``"codex:thread_123:turn_123:agentMessage:item_agent"``.
        :returns: None.
        """
        if not delta:
            return
        await self._enqueue(_DeltaChunk(message_id=message_id, delta=delta))

    async def append_tool_output(self, delta: str, *, call_id: str) -> None:
        """Queue command output for coalesced delivery.

        :param delta: Command stdout/stderr fragment, e.g. ``"collecting..."``.
        :param call_id: Codex ``commandExecution`` item id.
        :returns: None.
        """
        if not delta or not call_id:
            return
        await self._enqueue(_DeltaChunk(message_id=None, delta=delta, tool_call_id=call_id))

    async def append_reasoning(self, delta: str, *, started: bool) -> None:
        """Queue reasoning text for coalesced delivery."""
        if not delta and not started:
            return
        await self._enqueue(
            _DeltaChunk(message_id=None, delta=delta, reasoning_started=started),
        )

    async def flush(self) -> None:
        """
        Flush all deltas queued before this call.

        :returns: None after all earlier deltas have been posted.
        """
        if self._worker_task is None:
            self._dropping_until_barrier = False
            return
        if self._worker_task.done():
            self._reap_stopped_worker()
            return
        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()
        self._queue.put_nowait(_DeltaFlushBarrier(done=done))
        if not self._dropping_until_barrier and await self._await_marker(
            done,
            "flush barrier",
            timeout_seconds=_DELTA_FLUSH_GRACE_SECONDS,
            log_timeout=False,
        ):
            return
        if not self._dropping_until_barrier:
            self._dropping_until_barrier = True
            _logger.warning(
                "Codex delta backlog did not drain within %.1fs; dropping transient "
                "output until the flush boundary (session=%s)",
                _DELTA_FLUSH_GRACE_SECONDS,
                self._session_id,
            )
        if await self._await_marker(done, "flush barrier after shedding"):
            return
        await self._cancel_and_reap_worker()

    async def close(self) -> None:
        """
        Flush pending deltas and stop the background worker.

        :returns: None after the worker has stopped.
        """
        worker = self._worker_task
        if worker is None:
            return
        # A worker that already stopped will never read the marker, so skip
        # straight to reaping it rather than waiting out the bound.
        if worker.done():
            self._reap_stopped_worker()
            return
        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()
        self._queue.put_nowait(_DeltaFlushStop(done=done))
        if not await self._await_marker(done, "stop marker"):
            await self._cancel_and_reap_worker()
        elif self._worker_task is worker:
            self._reap_stopped_worker()

    async def _await_marker(
        self,
        done: asyncio.Future[None],
        marker: str,
        *,
        timeout_seconds: float | None = None,
        log_timeout: bool = True,
    ) -> bool:
        """
        Wait for the worker to resolve a queue marker.

        Races the marker against the worker itself: a worker that stops will never
        resolve it, and at loop teardown the cancellation order between the worker
        and the caller is arbitrary, so waiting on the marker alone stalls for the
        full bound on an ordinary shutdown.

        :param done: Future the worker resolves for this marker.
        :param marker: Marker name used in the timeout log.
        :param timeout_seconds: Maximum seconds to wait.
        :param log_timeout: Whether to warn when the bound elapses.
        :returns: Whether the marker resolved or a stopped worker was reaped.
        """
        if timeout_seconds is None:
            timeout_seconds = _DELTA_MARKER_TIMEOUT_SECONDS
        worker = self._worker_task
        waiters: set[asyncio.Future[None] | asyncio.Task[None]] = {done}
        if worker is not None:
            waiters.add(worker)
        await asyncio.wait(
            waiters,
            return_when=asyncio.FIRST_COMPLETED,
            timeout=timeout_seconds,
        )
        if done.done():
            return True
        if worker is None or worker.done():
            self._reap_stopped_worker()
            return True
        if log_timeout:
            _logger.warning(
                "codex delta coalescer %s timed out after %.1fs (session=%s)",
                marker,
                timeout_seconds,
                self._session_id,
            )
        return False

    async def _cancel_and_reap_worker(self) -> None:
        """Cancel an unresponsive worker and discard its stale queued deltas."""
        worker = self._worker_task
        if worker is None:
            return
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        if self._worker_task is worker:
            self._reap_stopped_worker()

    def _ensure_worker(self) -> None:
        """
        Start the background worker if it is not already running.

        :returns: None.
        """
        if self._worker_task is not None and self._worker_task.done():
            self._reap_stopped_worker()
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(
                self._run(),
                name="codex-native-delta-coalescer",
            )

    async def _enqueue(self, chunk: _DeltaChunk) -> None:
        """Queue one transient chunk unless this segment already exceeded its budget."""
        if self._dropping_until_barrier:
            return
        queued_chars = self._queued_chars + len(chunk.delta)
        if queued_chars > _DELTA_QUEUE_CHAR_LIMIT:
            # A ready app-server socket can yield many events without giving a
            # newly-created worker CPU. Let a healthy worker drain once before
            # treating the full queue as relay backpressure.
            self._ensure_worker()
            await asyncio.sleep(0)
            if self._dropping_until_barrier:
                return
            queued_chars = self._queued_chars + len(chunk.delta)
        if queued_chars > _DELTA_QUEUE_CHAR_LIMIT:
            self._dropping_until_barrier = True
            _logger.warning(
                "Codex delta backlog exceeded %d chars; dropping transient output "
                "until the next flush boundary (session=%s)",
                _DELTA_QUEUE_CHAR_LIMIT,
                self._session_id,
            )
            return
        self._ensure_worker()
        self._queued_chars = queued_chars
        self._queue.put_nowait(chunk)

    def _reap_stopped_worker(self) -> None:
        """Reap a stopped worker and discard transient data it can no longer order."""
        worker = self._worker_task
        if worker is None or not worker.done():
            return
        worker_error: BaseException | None = None
        with contextlib.suppress(asyncio.CancelledError):
            worker_error = worker.exception()
        if worker_error is not None:
            _logger.warning(
                "Codex delta coalescer worker stopped unexpectedly; restarting",
                exc_info=(type(worker_error), worker_error, worker_error.__traceback__),
            )
        self._worker_task = None
        dropped_chunks = 0
        dropped_chars = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(item, _DeltaChunk):
                dropped_chunks += 1
                dropped_chars += len(item.delta)
            else:
                _resolve_marker(item.done)
        self._queued_chars = 0
        self._dropping_until_barrier = False
        if dropped_chunks:
            _logger.warning(
                "Codex delta coalescer discarded %d stale chunk(s) (%d chars) "
                "after its worker stopped (session=%s)",
                dropped_chunks,
                dropped_chars,
                self._session_id,
            )

    async def _run(self) -> None:
        """
        Drain queued deltas and flush barriers in FIFO order.

        :returns: None after a stop marker is processed.
        """
        buffer: list[str] = []
        buffer_chunk: _DeltaChunk | None = None
        buffered_chars = 0
        flush_deadline: float | None = None
        loop = asyncio.get_running_loop()
        while True:
            timeout = None
            if buffer and flush_deadline is not None:
                timeout = max(0.0, flush_deadline - loop.time())
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
            except TimeoutError:
                if not self._dropping_until_barrier:
                    await self._flush_buffer(buffer, chunk=buffer_chunk)
                buffer = []
                buffer_chunk = None
                buffered_chars = 0
                flush_deadline = None
                continue
            if isinstance(item, _DeltaChunk):
                self._queued_chars -= len(item.delta)
                if self._dropping_until_barrier:
                    buffer = []
                    buffer_chunk = None
                    buffered_chars = 0
                    flush_deadline = None
                    continue
                if (
                    buffer
                    and buffer_chunk is not None
                    and (
                        item.tool_call_id != buffer_chunk.tool_call_id
                        or (item.reasoning_started is None)
                        != (buffer_chunk.reasoning_started is None)
                        or (
                            item.reasoning_started is None
                            and item.message_id != buffer_chunk.message_id
                        )
                        or item.reasoning_started is True
                    )
                ):
                    await self._flush_buffer(buffer, chunk=buffer_chunk)
                    buffer = []
                    buffer_chunk = None
                    buffered_chars = 0
                    flush_deadline = None
                if not buffer:
                    flush_deadline = loop.time() + self._flush_interval_seconds
                    buffer_chunk = item
                buffer.append(item.delta)
                buffered_chars += len(item.delta)
                flush_text_line = (
                    item.tool_call_id is None
                    and item.reasoning_started is None
                    and "\n" in item.delta
                )
                if flush_text_line or buffered_chars >= self._flush_char_threshold:
                    await self._flush_buffer(buffer, chunk=buffer_chunk)
                    buffer = []
                    buffer_chunk = None
                    buffered_chars = 0
                    flush_deadline = None
                continue
            if isinstance(item, _DeltaFlushBarrier):
                if not self._dropping_until_barrier:
                    await self._flush_buffer(buffer, chunk=buffer_chunk)
                buffer = []
                buffer_chunk = None
                buffered_chars = 0
                flush_deadline = None
                self._dropping_until_barrier = False
                _resolve_marker(item.done)
                continue
            if not self._dropping_until_barrier:
                await self._flush_buffer(buffer, chunk=buffer_chunk)
            self._dropping_until_barrier = False
            _resolve_marker(item.done)
            return

    async def _flush_buffer(
        self,
        buffer: list[str],
        *,
        chunk: _DeltaChunk | None,
    ) -> None:
        """
        Post a non-empty coalesced delta buffer to AP.

        :param buffer: Buffered text fragments, e.g. ``["hel", "lo"]``.
        :param chunk: First chunk in the buffer, which carries its stream ids.
        :returns: None.
        """
        if not buffer:
            return
        assert chunk is not None
        delta = "".join(buffer)
        if chunk.reasoning_started is not None:
            try:
                await _post_output_reasoning_delta(
                    self._client,
                    self._session_id,
                    delta,
                    started=chunk.reasoning_started,
                )
            except Exception:  # preserve the long-lived forwarder.
                _logger.warning("Codex forwarder reasoning delta flush failed", exc_info=True)
            return
        if chunk.tool_call_id is not None:
            try:
                await _post_tool_output_delta(
                    self._client,
                    self._session_id,
                    delta,
                    call_id=chunk.tool_call_id,
                )
            except Exception:  # preserve the long-lived forwarder.
                _logger.warning("Codex forwarder tool-output delta flush failed", exc_info=True)
            return
        index: int | None = None
        final: bool | None = None
        if chunk.message_id is not None:
            index = self._next_index_by_message_id.get(chunk.message_id, 0)
            self._next_index_by_message_id[chunk.message_id] = index + 1
            final = False
        try:
            await _post_output_text_delta(
                self._client,
                self._session_id,
                delta,
                message_id=chunk.message_id,
                index=index,
                final=final,
            )
        except Exception:  # preserve the long-lived forwarder.
            _logger.warning("Codex forwarder delta flush failed", exc_info=True)


# Posted together so each token post is a self-contained cumulative snapshot;
# older servers read an omitted cache count as zero cached tokens.
_CUMULATIVE_TOKEN_KEYS = (
    "cumulative_input_tokens",
    "cumulative_cache_read_input_tokens",
    "cumulative_output_tokens",
)


class _SessionUsageCoalescer:
    """
    Coalesce Codex token-usage updates before posting to AP.

    Codex can emit ``thread/tokenUsage/updated`` while assistant text
    is still streaming. This coalescer records only the latest values
    (latest-only, deduped) so repeated frames collapse to one post. The
    caller flushes it per usage frame (so the web UI cost badge updates
    live mid-turn) and again at turn/session boundaries (a no-op when
    nothing changed). Cumulative token counts are posted as one group, so
    a cache-miss turn still carries the unchanged cached total alongside
    its grown input/output totals.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        model: str | None = None,
        baseline: _UsageTotals | None = None,
    ) -> None:
        """
        Initialize the usage coalescer.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param model: Model name to attach to token posts, e.g. ``"gpt-5.5"``.
            Needed for child coalescers, created where ``forwarder_state`` is
            ``None`` and ``record()`` receives no model — without it the server
            cannot price the child's cumulative tokens. ``None`` for the parent
            coalescer, which learns its model via :meth:`record`.
        :param baseline: ``(input, cached input, output)`` token totals a forked
            child thread inherited, subtracted from its cumulative counts so the
            child posts only its own usage. ``None`` posts Codex's totals as-is.
        :returns: None.
        """
        self._client = client
        self._session_id = session_id
        self._pending: dict[str, int] = {}
        self._last_posted: dict[str, int] = {}
        self._model: str | None = model
        self._baseline = baseline

    def record(self, params: _JsonObject, model: str | None = None) -> None:
        """
        Record the latest usage values from one Codex notification.

        :param params: Codex ``thread/tokenUsage/updated`` params.
        :param model: Latest known Codex model for this thread, e.g.
            ``"gpt-5.1-codex"``. Retained so :meth:`flush` can attach it
            to every token post; the server needs it to price cumulative
            tokens into ``total_cost_usd``. ``None`` leaves the prior
            value unchanged (Codex sends usage and settings separately,
            so a usage frame on its own carries no model).
        :returns: None.
        """
        if model:
            self._model = model
        data = _session_usage_data_from_params(params)
        if data is None:
            return
        if self._baseline is not None:
            for key, inherited in zip(_CUMULATIVE_TOKEN_KEYS, self._baseline, strict=True):
                if key in data:
                    data[key] = max(0, data[key] - inherited)
        self._pending.update(data)

    async def flush(self) -> None:
        """
        Post changed pending usage values to AP.

        :returns: None after the pending usage update has been
            attempted.
        """
        if not self._pending:
            return
        data = {
            key: value
            for key, value in self._pending.items()
            if self._last_posted.get(key) != value
        }
        if not data:
            self._pending.clear()
            return
        if data.keys() & _CUMULATIVE_TOKEN_KEYS:
            # Re-attach every cumulative count so the post stays self-contained:
            # the latest pending value, else the last posted one when this frame
            # omitted the field (older servers read an omitted count as zero).
            for key in _CUMULATIVE_TOKEN_KEYS:
                if key in self._pending:
                    data[key] = self._pending[key]
                elif key in self._last_posted:
                    data[key] = self._last_posted[key]
        # Attach the model to every token-bearing post (not via the
        # changed-keys dedup, so it rides along even when only token
        # counts changed) — the server reprices cumulative tokens into
        # ``total_cost_usd`` per turn and needs the model each time.
        payload: _JsonObject = dict(data)
        if self._model:
            payload["model"] = self._model
        response = await _post_session_event(
            self._client,
            self._session_id,
            event_type="external_session_usage",
            data=payload,
        )
        _log_failed_session_event_post("external_session_usage", response)
        if response is not None and response.status_code < 400:
            self._last_posted.update(data)
            self._pending.clear()

    async def close(self) -> None:
        """
        Flush pending usage updates.

        :returns: None after the final usage flush has been attempted.
        """
        await self.flush()


@dataclass(frozen=True)
class _PendingCodexElicitation:
    """
    Background Omnigent hook wait for one Codex server-to-client request.

    :param thread_id: Codex thread id from the request params, e.g.
        ``"thread_abc123"``. ``None`` when the request did not carry
        thread scope.
    :param turn_id: Codex turn id from the request params, e.g.
        ``"turn_abc123"``. ``None`` when the request did not carry turn
        scope.
    :param request_id: Codex JSON-RPC request id, e.g. ``12``.
    :param elicitation_id: Omnigent elicitation id, e.g.
        ``"elicit_codex_abc123"``.
    """

    thread_id: str | None
    turn_id: str | None
    request_id: int | str
    elicitation_id: str


class _CodexElicitationTaskTracker:
    """
    Run Codex elicitation hook waits off the event-drain path.

    A real Codex TUI can answer a server-to-client request before the
    Omnigent web/REPL hook does. If the forwarder awaits the Omnigent hook inline,
    it stops draining app-server events and the web UI sees a stuck
    approval card until the hook timeout. This tracker lets the hook
    wait in the background and resolves it once the app-server emits the
    exact ``serverRequest/resolved`` notification for the same request id.
    """

    def __init__(self) -> None:
        """
        Initialize an empty pending-task tracker.

        :returns: None.
        """
        self._pending: dict[asyncio.Task[None], _PendingCodexElicitation] = {}
        self._posted_resolutions: set[str] = set()
        self._started_async_questions: set[str] = set()
        self._unanswered_async_questions: dict[str, asyncio.Task[None]] = {}
        # Whether ``GET /v1/info`` advertised async question cards; ``None`` until read.
        self._server_shows_async_question_cards: bool | None = None

    def start(
        self,
        client: httpx.AsyncClient,
        codex_client: CodexAppServerClient,
        *,
        session_id: str,
        event: CodexMessage,
    ) -> None:
        """
        Start one Omnigent hook bridge in the background.

        :param client: HTTP client for Omnigent hook posts.
        :param codex_client: Connected Codex app-server client used
            to send JSON-RPC results.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param event: Codex JSON-RPC request envelope.
        :returns: None.
        """
        params = event.get("params")
        params = params if isinstance(params, dict) else {}
        method = event.get("method")
        request_id = event.get("id")
        if not isinstance(method, str) or not _is_codex_request_id(request_id):
            _logger.warning("Codex forwarder cannot track malformed elicitation request")
            return
        task = asyncio.create_task(
            self._run_one(
                client,
                codex_client,
                session_id=session_id,
                event=event,
            ),
            name="codex-native-elicitation-hook",
        )
        self._pending[task] = _PendingCodexElicitation(
            thread_id=_thread_id_from_params(params),
            turn_id=_turn_id_from_payload(params.get("turn")) or _turn_id_from_payload(params),
            request_id=request_id,
            elicitation_id=codex_elicitation_id(
                session_id,
                method,
                request_id,
            ),
        )
        task.add_done_callback(self._discard_done)

    def start_async_question(
        self,
        client: httpx.AsyncClient,
        *,
        session_id: str,
        params: _JsonObject,
    ) -> None:
        """
        Publish one card per Codex async question and send each answer as a user message.

        The cards mirror the Codex TUI's queued questions: each is answered on
        its own, and the answer goes through the session's ordinary message
        path in the TUI's reply format.

        :param client: HTTP client for Omnigent hook and event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param params: Codex ``item/completed`` params for an ``agentMessage``.
        :returns: None.
        """
        for question in _codex_async_questions(params):
            if question.key in self._started_async_questions:
                continue
            self._started_async_questions.add(question.key)
            task = asyncio.create_task(
                self._run_async_question(client, session_id=session_id, question=question),
                name="codex-native-async-question",
            )
            self._pending[task] = _PendingCodexElicitation(
                thread_id=question.thread_id,
                turn_id=question.turn_id,
                request_id=question.request_id,
                elicitation_id=codex_elicitation_id(
                    session_id,
                    _CODEX_TOOL_REQUEST_USER_INPUT_METHOD,
                    question.request_id,
                ),
            )
            self._unanswered_async_questions[question.key] = task
            task.add_done_callback(self._discard_done)

    async def close_async_questions_for_user_message(
        self,
        client: httpx.AsyncClient,
        *,
        session_id: str,
        params: _JsonObject,
    ) -> None:
        """
        Close the async question cards a Codex user message clears.

        Like the Codex TUI queue: a tagged reply (from the TUI picker or a
        card) clears the questions it names, and any other user message,
        typed in the TUI or the web, clears every open question on the thread.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param params: Codex ``item/completed`` params.
        :returns: None.
        """
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            return
        thread_id = _thread_id_from_params(params)
        keys = _async_question_reply_keys(_user_message_text(item), self._started_async_questions)
        if not keys:
            keys = [
                key
                for key, task in self._unanswered_async_questions.items()
                if (pending := self._pending.get(task)) is not None
                and (thread_id is None or pending.thread_id == thread_id)
            ]
        for key in keys:
            await self._close_async_question(client, session_id, key)

    async def _close_async_question(
        self, client: httpx.AsyncClient, session_id: str, key: str
    ) -> None:
        """
        Close one async question card without sending an answer.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param key: Question key, e.g. ``"call_abc:0"``.
        :returns: None.
        """
        task = self._unanswered_async_questions.pop(key, None)
        pending = self._pending.get(task) if task is not None else None
        if task is None or pending is None:
            return
        # Resolve before dropping the hook wait: a dropped wait alone keeps the
        # card up for the server's re-park grace.
        await self._post_resolved_once(client, session_id, pending)
        task.cancel()

    async def resolve_by_server_notification(
        self,
        client: httpx.AsyncClient,
        *,
        session_id: str,
        params: _JsonObject,
    ) -> None:
        """
        Mark the hook wait resolved by Codex's explicit notification.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param params: ``serverRequest/resolved`` params, e.g.
            ``{"threadId": "thread_abc", "requestId": 12}``.
        :returns: None.
        """
        request_id = params.get("requestId")
        thread_id = _thread_id_from_params(params)
        for _task, pending in list(self._pending.items()):
            if _pending_elicitation_matches_resolution(
                pending,
                request_id=request_id,
                thread_id=thread_id,
            ):
                await self._post_resolved_once(client, session_id, pending)
                return

    async def resolve_by_terminal_turn_event(
        self,
        client: httpx.AsyncClient,
        *,
        session_id: str,
        params: _JsonObject,
    ) -> None:
        """
        Clear pending hook waits after Codex accepts a terminal turn.

        This is a conservative fallback for a missed
        ``serverRequest/resolved`` notification. Codex documents
        ``turn/completed`` as the terminal lifecycle event, including
        interrupted and failed turns, and terminal cleanup implies the
        app-server no longer has live server-to-client requests for that
        turn.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param params: Codex ``turn/completed`` params, e.g.
            ``{"threadId": "thread_abc", "turn": {"id": "turn_abc"}}``.
        :returns: None.
        """
        thread_id = _thread_id_from_params(params)
        turn_id = _turn_id_from_payload(params.get("turn")) or _turn_id_from_payload(params)
        # The Codex TUI drops its queued questions when their turn ends.
        for key, task in list(self._unanswered_async_questions.items()):
            pending = self._pending.get(task)
            if pending is not None and _pending_elicitation_matches_terminal_turn(
                pending, thread_id=thread_id, turn_id=turn_id
            ):
                await self._close_async_question(client, session_id, key)
        for _task, pending in list(self._pending.items()):
            if _pending_elicitation_matches_terminal_turn(
                pending,
                thread_id=thread_id,
                turn_id=turn_id,
            ):
                await self._post_resolved_once(client, session_id, pending)

    async def drain(self) -> None:
        """
        Wait for currently pending hook waits without cancelling them.

        :returns: None after every task that was pending at entry has
            reached a terminal state.
        """
        if not self._pending:
            return
        await asyncio.gather(*list(self._pending), return_exceptions=True)

    async def close(self) -> None:
        """
        Cancel all pending hook waits and wait for their cleanup.

        :returns: None after all background hook tasks have finished.
        """
        tasks = list(self._pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._posted_resolutions.clear()
        self._started_async_questions.clear()
        self._unanswered_async_questions.clear()

    async def _run_one(
        self,
        client: httpx.AsyncClient,
        codex_client: CodexAppServerClient,
        *,
        session_id: str,
        event: CodexMessage,
    ) -> None:
        """
        Run one hook bridge and log non-cancellation failures.

        :param client: HTTP client for Omnigent hook posts.
        :param codex_client: Connected Codex app-server client.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param event: Codex JSON-RPC request envelope.
        :returns: None.
        """
        try:
            await _handle_codex_elicitation_request(
                client,
                codex_client,
                session_id=session_id,
                event=event,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # keep the long-lived forwarder alive.
            _logger.warning(
                "Codex forwarder elicitation hook task failed: method=%s",
                event.get("method"),
                exc_info=True,
            )

    async def _run_async_question(
        self,
        client: httpx.AsyncClient,
        *,
        session_id: str,
        question: _CodexAsyncQuestion,
    ) -> None:
        """
        Wait for the Omnigent answer to one async question and send it on.

        :param client: HTTP client for Omnigent hook and event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param question: Parsed Codex async question.
        :returns: None.
        """
        key = question.key
        try:
            if not await self._async_question_cards_supported(client):
                return
            result = await _codex_elicitation_hook_result(
                client, session_id, event=_async_question_request_event(question)
            )
            # Absent once a user message or the turn's end cleared it.
            if self._unanswered_async_questions.pop(key, None) is None:
                return
            reply = _async_question_reply_text(question, result)
            if reply is not None:
                await _send_async_question_reply(client, session_id, question, reply)
        except asyncio.CancelledError:
            raise
        except Exception:  # keep the long-lived forwarder alive.
            _logger.warning(
                "Codex forwarder async question task failed: question=%s",
                key,
                exc_info=True,
            )
        finally:
            self._unanswered_async_questions.pop(key, None)

    async def _async_question_cards_supported(self, client: httpx.AsyncClient) -> bool:
        """
        Report whether the Omnigent server can show async question cards.

        Older servers treat a declined card as an interrupt, so the question
        stays terminal-only there.
        An unreadable ``/v1/info`` counts as unsupported and is read again later.

        :param client: HTTP client pointed at the Omnigent server.
        :returns: ``True`` when ``GET /v1/info`` reports
            ``codex_nonblocking_decline: true``.
        """
        if self._server_shows_async_question_cards is None:
            try:
                info = await client.get("/v1/info")
                info.raise_for_status()
                payload = info.json()
            except (httpx.HTTPError, ValueError):
                _logger.warning(
                    "Codex forwarder could not read server info; question stays in the terminal",
                    exc_info=True,
                )
                return False
            self._server_shows_async_question_cards = (
                isinstance(payload, dict) and payload.get("codex_nonblocking_decline") is True
            )
        return self._server_shows_async_question_cards

    def _discard_done(self, task: asyncio.Task[None]) -> None:
        """
        Remove a completed task and consume its terminal state.

        :param task: Completed hook task.
        :returns: None.
        """
        pending = self._pending.pop(task, None)
        if task.cancelled():
            if pending is not None:
                self._posted_resolutions.discard(pending.elicitation_id)
            return
        task.exception()
        if pending is not None:
            self._posted_resolutions.discard(pending.elicitation_id)

    async def _post_resolved_once(
        self,
        client: httpx.AsyncClient,
        session_id: str,
        pending: _PendingCodexElicitation,
    ) -> None:
        """
        Post one Omnigent resolution signal, suppressing duplicates.

        :param client: HTTP client for Omnigent event posts.
        :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
        :param pending: Pending hook wait metadata to resolve.
        :returns: None.
        """
        if pending.elicitation_id in self._posted_resolutions:
            return
        posted = await _post_external_elicitation_resolved(
            client,
            session_id,
            elicitation_id=pending.elicitation_id,
        )
        if posted:
            self._posted_resolutions.add(pending.elicitation_id)


def _pending_elicitation_matches_resolution(
    pending: _PendingCodexElicitation,
    *,
    request_id: object,
    thread_id: str | None,
) -> bool:
    """
    Return whether a Codex resolution targets a pending hook wait.

    :param pending: Pending hook wait metadata.
    :param request_id: Codex ``serverRequest/resolved.requestId``,
        e.g. ``12``.
    :param thread_id: Codex ``serverRequest/resolved.threadId``, e.g.
        ``"thread_abc"``, or ``None`` if absent.
    :returns: ``True`` when the notification matches the same request id
        and, when present, the same thread id.
    """
    if pending.request_id != request_id:
        return False
    return pending.thread_id is None or thread_id is None or pending.thread_id == thread_id


def _pending_elicitation_matches_terminal_turn(
    pending: _PendingCodexElicitation,
    *,
    thread_id: str | None,
    turn_id: str | None,
) -> bool:
    """
    Return whether a terminal Codex turn clears a pending hook wait.

    :param pending: Pending hook wait metadata.
    :param thread_id: Codex terminal event thread id, e.g.
        ``"thread_abc"``, or ``None`` if absent.
    :param turn_id: Codex terminal event turn id, e.g.
        ``"turn_abc"``, or ``None`` if absent.
    :returns: ``True`` when the terminal event shares a concrete turn
        or thread scope with the pending request.
    """
    if pending.thread_id is not None and thread_id is not None and pending.thread_id != thread_id:
        return False
    if pending.turn_id is not None and turn_id is not None:
        return pending.turn_id == turn_id
    if pending.thread_id is not None and thread_id is not None:
        return pending.thread_id == thread_id
    return False


async def _sleep(seconds: float) -> None:
    """
    Stubbable indirection for Codex forwarder sleeps.

    Exists so tests can stub retry delays without patching
    ``asyncio.sleep`` through the imported module singleton.

    :param seconds: Delay in seconds.
    :returns: None after the sleep completes.
    """
    await asyncio.sleep(seconds)


async def supervise_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    app_server_url: str,
    thread_id: str,
    client: CodexAppServerClient | None = None,
    auth: httpx.Auth | None = None,
    ap_transport: httpx.AsyncBaseTransport | None = None,
    relaunch_terminal: Callable[[str, str], Awaitable[None]] | None = None,
) -> None:
    """
    Mirror Codex app-server notifications into an Omnigent session.

    :param base_url: Omnigent server base URL, e.g.
        ``"http://127.0.0.1:6767"``.
    :param headers: Static HTTP headers for Omnigent requests.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param app_server_url: Codex app-server transport, e.g.
        ``"ws://127.0.0.1:9876"``. Used to (re)connect a fallback
        client when ``client`` is ``None`` and persisted to bridge
        state on thread rotation, so the executor keeps reaching the
        live app-server after a native ``/clear``.
    :param thread_id: Codex thread id to subscribe to.
    :param client: Optional already-connected client. Fresh Codex
        sessions pass the listener that observed ``thread/started``;
        the forwarder still calls ``thread/resume`` once the id is
        known so that connection receives turn/item notifications.
    :param auth: Optional HTTP auth for long-lived remote sessions.
    :param ap_transport: Optional HTTP transport for the Omnigent client,
        e.g. ``httpx.MockTransport(...)`` for tests.
    :param relaunch_terminal: Optional ``(session_id, thread_id)`` callback that
        reattaches the session's Codex TUI to a thread this forwarder started,
        awaited once the forwarder has subscribed to it.
    :returns: None. Runs until cancelled or the app-server connection
        closes.
    """
    # Bind bridge dir so failed durable-event posts can be dead-lettered (#1120).
    _dead_letter_dir.set(bridge_dir)
    # Resume backfill and live notifications can post concurrently. Serialize
    # durable items per AP session so an older retry cannot land after a newer item.
    _conversation_item_locks.set({})
    if client is None:
        client = client_for_transport(app_server_url, client_name="omnigent-codex-forwarder")
        await client.connect()
    from omnigent.cli_auth import open_server_client

    async with open_server_client(
        base_url,
        headers=headers,
        auth=auth,
        timeout=httpx.Timeout(30.0),
        transport=ap_transport,
    ) as ap_client:
        # Synthesize the thread's MCP startup round (see the comment on
        # _CODEX_MCP_STARTUP_STATUS_METHOD): the fresh-launch forwarder
        # starts right at thread creation, which is when codex boots its
        # configured MCP servers. Skipped when the bridge already carries
        # round state (forwarder reconnect mid-session).
        mcp_settle_timer = await _seed_mcp_startup_round(
            ap_client, session_id=session_id, bridge_dir=bridge_dir
        )
        target = _ForwarderTarget(
            session_id=session_id,
            thread_id=thread_id,
            delta_coalescer=_OutputTextDeltaCoalescer(ap_client, session_id),
            usage_coalescer=_SessionUsageCoalescer(ap_client, session_id),
            elicitation_tracker=_CodexElicitationTaskTracker(),
        )
        forwarder_state = _CodexForwarderState(
            parent_session_id=session_id,
            codex_client=client,
            child_usage_baseline_dir=bridge_dir,
        )
        side_chat.register_side_chat_forwarder(
            bridge_dir,
            codex_client=client,
            ap_client=ap_client,
            forwarder_state=forwarder_state,
        )
        # Released when the live event stream shows the thread became
        # active (its first turn materializes the rollout). Lets the
        # subscribe task park instead of blind-polling ``thread/resume``
        # for a fresh, still-empty thread. Recreated per thread on rotation.
        thread_active = asyncio.Event()
        subscribe_task = asyncio.create_task(
            _subscribe_until_ready(
                client,
                ap_client,
                session_id=target.session_id,
                bridge_dir=bridge_dir,
                thread_id=target.thread_id,
                usage_coalescer=target.usage_coalescer,
                elicitation_tracker=target.elicitation_tracker,
                forwarder_state=forwarder_state,
                ready_signal=thread_active,
            ),
            name="codex-native-forwarder-subscribe",
        )
        side_chat_task = asyncio.create_task(
            _drive_side_chat_requests(
                client, ap_client=ap_client, bridge_dir=bridge_dir, target=target
            ),
            name="codex-native-forwarder-side-chat",
        )
        await _sleep(0)
        stream_error: BaseException | None = None
        try:
            async for event in client.iter_events():
                try:
                    superseded_session_id = target.session_id
                    rotated = await _maybe_rotate_session_on_thread_started(
                        ap_client=ap_client,
                        target=target,
                        bridge_dir=bridge_dir,
                        app_server_url=app_server_url,
                        event=event,
                        forwarder_state=forwarder_state,
                    )
                    if rotated:
                        await _clear_superseded_background_work(
                            ap_client, superseded_session_id, forwarder_state
                        )
                        forwarder_state.note_parent_rotation(target.session_id)
                        subscribe_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await subscribe_task
                        # Fresh thread after a /clear rotation — start its
                        # own active signal so the new subscription parks
                        # until the rotated thread's first turn.
                        thread_active = asyncio.Event()
                        subscribe_task = asyncio.create_task(
                            _subscribe_until_ready(
                                client,
                                ap_client,
                                session_id=target.session_id,
                                bridge_dir=bridge_dir,
                                thread_id=target.thread_id,
                                usage_coalescer=target.usage_coalescer,
                                elicitation_tracker=target.elicitation_tracker,
                                forwarder_state=forwarder_state,
                                ready_signal=thread_active,
                                on_subscribed=(
                                    None
                                    if relaunch_terminal is None
                                    else functools.partial(
                                        _relaunch_terminal_on_forwarder_thread,
                                        relaunch_terminal,
                                        forwarder_state,
                                        session_id=target.session_id,
                                        thread_id=target.thread_id,
                                    )
                                ),
                            ),
                            name="codex-native-forwarder-subscribe",
                        )
                        continue
                    # Release the subscribe task as soon as the thread shows
                    # activity (rollout now exists), so it resumes instead of
                    # waiting forever on an idle fresh thread.
                    if not thread_active.is_set() and _event_indicates_thread_active(event):
                        thread_active.set()
                    # Surface a /side ephemeral fork as its own sub-agent (rail)
                    # child. No-op unless this event is a fork of the active
                    # thread; once mapped, the fork's events route to the child.
                    await side_chat.register_side_fork_child(
                        ap_client,
                        forwarder_state=forwarder_state,
                        parent_session_id=target.session_id,
                        parent_thread_id=target.thread_id,
                        event=event,
                    )
                    try:
                        await _post_missed_turn_start(
                            ap_client,
                            session_id=target.session_id,
                            bridge_dir=bridge_dir,
                            thread_id=target.thread_id,
                            event=event,
                            forwarder_state=forwarder_state,
                        )
                    except Exception:
                        _logger.warning(
                            "Codex forwarder missed turn-start recovery failed", exc_info=True
                        )
                    handle = functools.partial(
                        _handle_event,
                        ap_client,
                        session_id=target.session_id,
                        bridge_dir=bridge_dir,
                        event=event,
                        delta_coalescer=target.delta_coalescer,
                        usage_coalescer=target.usage_coalescer,
                        elicitation_tracker=target.elicitation_tracker,
                        expected_thread_id=target.thread_id,
                        codex_client=client,
                        forwarder_state=forwarder_state,
                    )
                    # Sub-agents share this socket; their posts must not delay the parent.
                    if not forwarder_state.enqueue_child_event(
                        ap_client,
                        event,
                        functools.partial(handle, usage_frame_recorded=True),
                        parent_thread_id=target.thread_id,
                    ):
                        await handle()
                except Exception:  # keep the long-lived mirror alive.
                    _logger.warning("Codex forwarder event handling failed", exc_info=True)
        except BaseException as exc:
            stream_error = exc
            raise
        finally:
            side_chat.unregister_side_chat_forwarder(bridge_dir, client)
            # Stop producers before draining their output while the HTTP client is open.
            background_tasks = [subscribe_task, side_chat_task]
            if mcp_settle_timer is not None:
                background_tasks.append(mcp_settle_timer)
            if forwarder_state.background_terminal_poll is not None:
                background_tasks.append(forwarder_state.background_terminal_poll)
            for task in background_tasks:
                task.cancel()
            results = await asyncio.gather(*background_tasks, return_exceptions=True)
            cleanup_errors = [
                result
                for result in results
                if isinstance(result, BaseException)
                and not isinstance(result, asyncio.CancelledError)
            ]
            # A rate limit can't hold up shutdown; undelivered durable events are dead-lettered.
            _mark_closing(ap_client)
            # Child lanes run first: their queued handlers use the shared tracker.
            for close in (
                forwarder_state.close_child_streams,
                target.delta_coalescer.close,
                target.usage_coalescer.close,
                target.elicitation_tracker.close,
                client.close,
            ):
                try:
                    await close()
                except BaseException as exc:  # noqa: BLE001 - finish all closers, even on cancellation.
                    cleanup_errors.append(exc)
            # After the closers, so a cancellation here cannot skip them; the HTTP
            # client is still open. Skipped when the stream itself was cancelled:
            # the session is being torn down, not stranded.
            if not isinstance(stream_error, asyncio.CancelledError):
                try:
                    await _fail_mcp_startup_on_forwarder_exit(
                        ap_client, session_id=target.session_id, bridge_dir=bridge_dir
                    )
                except asyncio.CancelledError as exc:
                    cleanup_errors.append(exc)
                except Exception:  # best effort, like the closers above.
                    _logger.warning(
                        "Codex forwarder could not fail the pending MCP startup round",
                        exc_info=True,
                    )
            for error in cleanup_errors[1 if stream_error is None else 0 :]:
                _logger.warning(
                    "Codex forwarder cleanup failed",
                    exc_info=(type(error), error, error.__traceback__),
                )
            if stream_error is None and cleanup_errors:
                raise cleanup_errors[0]


async def _drive_side_chat_requests(
    codex_client: CodexAppServerClient,
    *,
    ap_client: httpx.AsyncClient,
    bridge_dir: Path,
    target: _ForwarderTarget,
) -> None:
    """
    Fork the ``/side`` questions the executor recorded, on this connection.

    The fork has to happen here: whoever calls ``thread/fork`` owns the fork's
    event stream, and the executor's client closes as soon as it submits the
    turn, so a fork made there streams its answer into a dead connection. The
    fork's ``thread/started`` then registers the rail child through the normal
    event path.

    A request is removed only after it has been handled (:func:`peek` +
    :func:`discard`), never on read, so a fork failure or a not-yet-ready parent
    thread can't silently swallow a ``/side`` question:

    * Parent thread not ready yet: leave every request in place and retry next
      cycle, rather than consuming into the void.
    * Fork/turn failure: isolate per request (one bad question can't drop its
      siblings), post a visible notice so the loss is never silent, then discard
      the request so the same failure isn't retried forever.

    :param codex_client: The forwarder's long-lived app-server client.
    :param ap_client: HTTP client for Omnigent event posts (failure notices).
    :param bridge_dir: Native Codex bridge directory holding the requests.
    :param target: Live forwarder target, read for the current parent thread id.
    :returns: None. Runs until cancelled.
    """
    while True:
        try:
            # Leave requests pending until a parent thread can accept them.
            if target.thread_id is not None:
                requests = await asyncio.to_thread(side_chat.peek_side_chat_requests, bridge_dir)
                for request in requests:
                    # The parent may change while filesystem I/O is in progress.
                    parent_thread_id = target.thread_id
                    if parent_thread_id is None:
                        break
                    try:
                        child_thread_id = await side_chat.open_side_chat_on_client(
                            codex_client,
                            ap_client=ap_client,
                            parent_session_id=target.session_id,
                            parent_thread_id=parent_thread_id,
                            question=request.question,
                            bridge_dir=bridge_dir,
                        )
                        if child_thread_id is None:
                            raise RuntimeError("thread/fork returned no thread id")
                    except Exception:  # one bad request must not drop the rest.
                        _logger.warning(
                            "Codex /side fork failed for %s", request.path, exc_info=True
                        )
                        await _post_side_chat_failed_notice(
                            ap_client, target.session_id, request.path.stem
                        )
                    # Finish acknowledging handled requests before a replacement
                    # forwarder can pick them up, including during cancellation.
                    discard = asyncio.create_task(
                        asyncio.to_thread(side_chat.discard_side_chat_request, request.path)
                    )
                    try:
                        await asyncio.shield(discard)
                    finally:
                        await discard
        except Exception:  # keep the drain loop alive.
            _logger.warning("Codex /side drain iteration failed", exc_info=True)
        await _sleep(_SIDE_CHAT_POLL_SECONDS)


async def _post_side_chat_failed_notice(
    client: httpx.AsyncClient, session_id: str, request_key: str
) -> None:
    """
    Surface a visible notice when a ``/side`` chat could not be opened.

    Best-effort: a failed notice must not itself break the drain loop. The
    request key (the request file's stem) makes the notice idempotent so a
    retry can't double-post.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Parent Omnigent conversation id.
    :param request_key: Stable per-request id for idempotency.
    :returns: None.
    """
    await _post_assistant_notice(
        client,
        session_id,
        marker=f"side-chat-error-{request_key}",
        text="Couldn't open a side chat for that /side request. Try again.",
    )


async def _post_assistant_notice(
    client: httpx.AsyncClient, session_id: str, *, marker: str, text: str
) -> None:
    """
    Post a best-effort assistant notice to an Omnigent session.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param marker: Stable response and source id that makes the notice
        idempotent, e.g. ``"side-chat-error-req_1"``.
    :param text: Notice text shown to the user.
    :returns: None.
    """
    try:
        await _post_external_item(
            client,
            session_id,
            item_type="message",
            item_data={
                "role": "assistant",
                "agent": _AGENT_NAME,
                "content": [{"type": "output_text", "text": text}],
            },
            response_id=marker,
            source_id=marker,
        )
    except Exception:  # the notice is best-effort.
        _logger.warning("Codex forwarder notice could not be posted: %s", marker, exc_info=True)


async def _maybe_rotate_session_on_thread_started(
    *,
    ap_client: httpx.AsyncClient,
    target: _ForwarderTarget,
    bridge_dir: Path,
    app_server_url: str,
    event: CodexMessage,
    forwarder_state: _CodexForwarderState | None = None,
) -> bool:
    """
    Rotate Omnigent ownership when Codex starts a new native thread.

    Native Codex ``/clear`` starts a fresh app-server thread in the
    existing terminal. The forwarder must move the Omnigent session binding
    to a fresh conversation and then subscribe this same app-server
    connection to the new thread; otherwise web messages keep targeting
    the old thread and streaming appears to end.

    :param ap_client: Omnigent HTTP client used for session rotation.
    :param target: Mutable current AP/Codex target.
    :param bridge_dir: Native Codex bridge directory.
    :param app_server_url: Codex app-server transport, e.g.
        ``"ws://127.0.0.1:9876"``. Persisted to bridge state for the
        replacement session.
    :param event: Codex app-server notification envelope.
    :param forwarder_state: Connection state whose child lanes still hold
        handlers bound to the target's current coalescers and tracker.
    :returns: ``True`` when rotation occurred.
    """
    new_thread_id = _thread_id_from_started_event(event)
    if new_thread_id is None or new_thread_id == target.thread_id:
        return False
    if forwarder_state is not None and forwarder_state.session_for_child_thread(new_thread_id):
        return False
    # A Codex AgentControl child thread emits ``thread/started`` when it
    # begins. That event must not rotate the parent Omnigent session — the child
    # is discovered later via a ``collabAgentToolCall`` item and routed to
    # its own Omnigent child session by ``_handle_event``.
    if _thread_started_is_subagent(event):
        return False
    # Codex CLI 0.150.1 emits a second ``thread/started`` mid-turn for an
    # internal system/housekeeping thread (``ephemeral=true``, ``path=null``).
    # That thread is never persistable and cannot host goals; rotating onto it
    # strands the real turn's output as stale. Ignore all ephemeral threads.
    if _thread_started_is_ephemeral(event):
        return False
    # Queued child handlers captured this target's tracker and coalescers;
    # deliver them before those are closed, as the serial loop used to.
    if forwarder_state is not None:
        await forwarder_state.settle_child_lanes()
    old_delta_coalescer = target.delta_coalescer
    await old_delta_coalescer.flush()
    old_usage_coalescer = target.usage_coalescer
    await old_usage_coalescer.flush()
    old_elicitation_tracker = target.elicitation_tracker
    old_session_id = target.session_id
    new_session_id = await _create_thread_replacement_session(
        client=ap_client,
        old_session_id=old_session_id,
        bridge_dir=bridge_dir,
        app_server_url=app_server_url,
        new_thread_id=new_thread_id,
    )
    target.session_id = new_session_id
    target.thread_id = new_thread_id
    target.delta_coalescer = _OutputTextDeltaCoalescer(ap_client, new_session_id)
    target.usage_coalescer = _SessionUsageCoalescer(ap_client, new_session_id)
    target.elicitation_tracker = _CodexElicitationTaskTracker()
    await old_delta_coalescer.close()
    await old_usage_coalescer.close()
    await old_elicitation_tracker.close()
    _logger.info(
        "Codex forwarder rotated Omnigent session after native thread switch: "
        "old_session=%s new_session=%s new_thread=%s",
        old_session_id,
        new_session_id,
        new_thread_id,
    )
    await post_clear_supersession(
        ap_client,
        old_session_id=old_session_id,
        new_session_id=new_session_id,
        agent_name=_AGENT_NAME,
    )
    return True


async def _create_thread_replacement_session(
    *,
    client: httpx.AsyncClient,
    old_session_id: str,
    bridge_dir: Path,
    app_server_url: str,
    new_thread_id: str,
) -> str:
    """
    Create and activate the Omnigent session for a new native Codex thread.

    :param client: Omnigent HTTP client.
    :param old_session_id: Session being rotated away from, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Codex bridge directory.
    :param app_server_url: Codex app-server transport, e.g.
        ``"ws://127.0.0.1:9876"``. Written to the replacement session's
        bridge state so the executor reaches the live app-server after
        rotation (a unix path here would clobber the ws:// URL).
    :param new_thread_id: Newly started Codex thread id, e.g.
        ``"thread_new"``.
    :returns: New Omnigent session id, e.g. ``"conv_new"``.
    :raises httpx.HTTPStatusError: If Omnigent rejects the create, bind,
        external-session update, or terminal transfer calls.
    :raises RuntimeError: If the old session snapshot or create
        response is malformed.
    """
    old = await _fetch_session_snapshot(client, old_session_id)
    agent_id = old.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        raise RuntimeError(f"session {old_session_id!r} has no agent_id")
    runner_id = old.get("runner_id")
    labels_value = old.get("labels")
    labels = (
        {str(key): str(value) for key, value in labels_value.items()}
        if isinstance(labels_value, dict)
        else {}
    )
    state = read_bridge_state(bridge_dir)
    if CODEX_NATIVE_BRIDGE_ID_LABEL_KEY not in labels:
        labels[CODEX_NATIVE_BRIDGE_ID_LABEL_KEY] = old_session_id

    create_body = clear_replacement_create_body(old, agent_id=agent_id, labels=labels)
    create_resp = await client.post("/v1/sessions", json=create_body)
    if (unfiled_body := unfiled_clear_replacement_body(create_body, create_resp)) is not None:
        create_resp = await client.post("/v1/sessions", json=unfiled_body)
    create_resp.raise_for_status()
    created = create_resp.json()
    new_session_id = created.get("id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise RuntimeError("Codex thread replacement response did not include id")

    if isinstance(runner_id, str) and runner_id:
        bind_resp = await client.patch(
            f"/v1/sessions/{url_component(new_session_id)}",
            json={"runner_id": runner_id},
        )
        bind_resp.raise_for_status()

    external_resp = await client.patch(
        f"/v1/sessions/{url_component(new_session_id)}",
        json={"external_session_id": new_thread_id},
    )
    external_resp.raise_for_status()

    terminal_id = terminal_resource_id("codex", "main")
    transfer_resp = await client.post(
        (
            f"/v1/sessions/{url_component(old_session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}/transfer"
        ),
        json={"target_session_id": new_session_id},
    )
    transfer_resp.raise_for_status()

    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id=new_session_id,
            socket_path=app_server_url,
            thread_id=new_thread_id,
            codex_home=(
                state.codex_home
                if state is not None
                else str(codex_home_for_bridge_dir(bridge_dir))
            ),
            # Carry the workspace across the rotation, or the executor
            # falls back to the harness process's own cwd for new turns.
            cwd=state.cwd if state is not None else None,
        ),
    )

    clear_resp = await client.patch(
        f"/v1/sessions/{url_component(old_session_id)}",
        json={"runner_id": ""},
    )
    if clear_resp.status_code >= 400:
        _logger.warning(
            "Failed to clear old codex-native runner binding after thread switch; "
            "old_session=%s new_session=%s status=%s body=%s",
            old_session_id,
            new_session_id,
            clear_resp.status_code,
            clear_resp.text,
        )
    return new_session_id


async def _fetch_session_snapshot(client: httpx.AsyncClient, session_id: str) -> _JsonObject:
    """
    Fetch an Omnigent session snapshot for Codex session rotation.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: Decoded JSON session snapshot.
    :raises httpx.HTTPStatusError: If Omnigent rejects the request.
    :raises RuntimeError: If the response is not a JSON object.
    """
    resp = await client.get(f"/v1/sessions/{url_component(session_id)}")
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Codex session snapshot response was not an object")
    return payload


async def _relaunch_terminal_on_forwarder_thread(
    relaunch_terminal: Callable[[str, str], Awaitable[None]],
    forwarder_state: _CodexForwarderState,
    *,
    session_id: str,
    thread_id: str,
) -> None:
    """
    Reattach the session's TUI when the forwarder, not the TUI, started its thread.

    A TUI ``/clear`` already shows the new thread. A web clear-context answer
    leaves the TUI on the planning thread, and Codex cannot switch it remotely.

    :param relaunch_terminal: ``(session_id, thread_id)`` relaunch callback.
    :param forwarder_state: Forwarder state recording the thread it started.
    :param session_id: Omnigent session now owning the thread, e.g. ``"conv_new"``.
    :param thread_id: Newly subscribed Codex thread id, e.g. ``"thread_fresh"``.
    :returns: None. Relaunch failures are logged and do not stop forwarding.
    """
    if forwarder_state.forwarder_started_thread_id != thread_id:
        return
    try:
        await relaunch_terminal(session_id, thread_id)
    except Exception:
        _logger.warning(
            "Codex terminal relaunch on thread %s failed for session %s",
            thread_id,
            session_id,
            exc_info=True,
        )


async def _subscribe_until_ready(
    client: CodexAppServerClient,
    ap_client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    usage_coalescer: _SessionUsageCoalescer,
    elicitation_tracker: _CodexElicitationTaskTracker,
    forwarder_state: _CodexForwarderState | None = None,
    ready_signal: asyncio.Event | None = None,
    on_subscribed: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """
    Subscribe this app-server connection to a Codex thread.

    A resume session's thread already has a persisted rollout. Healthy idle
    reconnects exclude old turns, while an interrupted forwarder replays from
    the bridge's persisted active turn so completed items observed by Codex but
    not acknowledged by Omnigent are recovered.

    A fresh TUI-created thread, however, has *no* rollout until its first
    turn runs — Codex defers materialization for a new thread, so
    ``thread/resume`` rejects it with ``no rollout found``. Rather than
    blind-poll that state (which hammers the app-server for the entire
    idle window before the user's first turn), this parks on
    *ready_signal* and only retries once the caller observes the thread
    become active on the live event stream (its first turn, which
    materializes the rollout). ``thread/status/changed``/turn/item events
    reach the connection without a successful resume, so the caller can
    detect activity and set the signal. A short poll still covers the
    brief window between "thread active" and the rollout being flushed.

    The delivery scope is released between resume attempts unless replay is
    owed; a successful attempt keeps it through sync and replay. Replay-owed
    reconnects keep it so no live turn replaces the bridge's recovery cursor
    before the replay lands.

    If Codex cannot list turns, retry without history so live notifications
    can still be mirrored. Items preceding that subscription remain unreplayed.

    :param client: Codex app-server client.
    :param ap_client: Omnigent HTTP client used for replayed items.
    :param session_id: Omnigent conversation id.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id.
    :param usage_coalescer: Token-usage coalescer for replayed
        app-server events.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param forwarder_state: Optional mutable forwarder state that
        receives thread metadata from the resume response.
    :param ready_signal: Set by the caller when it observes the thread
        become active (rollout now exists). While unset, a not-ready
        thread parks here instead of polling. ``None`` falls back to the
        fixed-interval retry (used where no live event stream drives the
        signal).
    :param on_subscribed: Awaited once after a successful subscription and its
        replay, outside the delivery scope. Not called when subscribing fails.
    :returns: None.
    """
    bridge_state = read_bridge_state(bridge_dir)
    replay_from_turn_id = (
        bridge_state.active_turn_id
        if bridge_state is not None and bridge_state.thread_id == thread_id
        else None
    )
    shell_pending = (
        bridge_state is not None
        and bridge_state.thread_id == thread_id
        and bridge_state.pending_shell_command_id is not None
    )
    saw_not_ready = False
    history_unavailable = False
    resume_timeout = _SUBSCRIBE_RESUME_TIMEOUT_SECONDS
    replay_owed = replay_from_turn_id is not None or shell_pending
    async with (
        _conversation_item_delivery_scope(session_id) if replay_owed else contextlib.nullcontext()
    ):
        while True:
            async with _conversation_item_delivery_scope(session_id):
                received_live_items = client.is_subscribed_to_thread(thread_id)
                params: _JsonObject = {"threadId": thread_id}
                if history_unavailable or (
                    not saw_not_ready and replay_from_turn_id is None and not shell_pending
                ):
                    params["excludeTurns"] = True
                timed_out = False
                try:
                    response = await asyncio.wait_for(
                        client.request("thread/resume", params),
                        timeout=resume_timeout,
                    )
                except TimeoutError:
                    response = None
                    timed_out = True
                except asyncio.CancelledError:
                    raise
                # App-server error envelopes are surfaced as RuntimeError.
                except Exception as exc:
                    if (
                        not params.get("excludeTurns")
                        and isinstance(exc, CodexAppServerResponseError)
                        and exc.code == -32601
                        and exc.message == "list_turns is not supported yet"
                    ):
                        history_unavailable = True
                        _logger.warning(
                            "Codex cannot list turns for thread %s; subscribing without history. "
                            "Items before this subscription cannot be replayed.",
                            thread_id,
                        )
                        continue
                    if not _is_thread_not_ready_error(exc):
                        _logger.warning(
                            "failed to subscribe to Codex thread %s", thread_id, exc_info=True
                        )
                        return
                    response = None
                    timed_out = False
                if response is not None:
                    await _finish_subscription(
                        ap_client,
                        response,
                        codex_client=client,
                        session_id=session_id,
                        bridge_dir=bridge_dir,
                        thread_id=thread_id,
                        usage_coalescer=usage_coalescer,
                        elicitation_tracker=elicitation_tracker,
                        forwarder_state=forwarder_state,
                        received_live_items=received_live_items,
                        replay_from_turn_id=replay_from_turn_id,
                        replay_history=not history_unavailable,
                    )
                    break
            if timed_out:
                _logger.warning(
                    "Codex thread/resume for %s did not answer within %.0fs; retrying",
                    thread_id,
                    resume_timeout,
                )
                resume_timeout = min(resume_timeout * 2, _SUBSCRIBE_RESUME_MAX_TIMEOUT_SECONDS)
                await _sleep(_SUBSCRIBE_RETRY_DELAY_SECONDS)
                continue
            if not saw_not_ready:
                _logger.info(
                    "Codex thread %s is not ready yet (no/empty rollout); retrying subscription",
                    thread_id,
                )
            saw_not_ready = True
            if ready_signal is not None and not ready_signal.is_set():
                # Idle fresh thread: no rollout until the first turn, and
                # no reason to poll meanwhile. Park until the caller's
                # event loop observes the thread go active.
                await ready_signal.wait()
            else:
                # No signal wired (fallback), or the thread is active but
                # its rollout isn't flushed yet (brief race) — a short
                # poll covers that window.
                await _sleep(_SUBSCRIBE_RETRY_DELAY_SECONDS)
    if on_subscribed is not None:
        await on_subscribed()


async def _finish_subscription(
    ap_client: httpx.AsyncClient,
    response: CodexMessage,
    *,
    codex_client: CodexAppServerClient,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    usage_coalescer: _SessionUsageCoalescer,
    elicitation_tracker: _CodexElicitationTaskTracker,
    forwarder_state: _CodexForwarderState | None,
    received_live_items: bool,
    replay_from_turn_id: str | None,
    replay_history: bool,
) -> None:
    """
    Sync thread metadata from a successful resume and replay its snapshot.

    The caller holds the session's delivery scope, so no live post lands
    between the resume and its replay.

    :param ap_client: Omnigent HTTP client used for replayed items.
    :param response: Successful ``thread/resume`` response envelope.
    :param codex_client: Codex app-server client, for the thread's goal.
    :param session_id: Omnigent conversation id.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id.
    :param usage_coalescer: Token-usage coalescer for replayed events.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param forwarder_state: Optional mutable forwarder state that
        receives thread metadata from the resume response.
    :param received_live_items: Whether this connection was already
        subscribed (and so received live items) before the resume.
    :param replay_from_turn_id: Interrupted turn to replay from, if any.
    :param replay_history: Whether Codex returned history for reconciliation.
    :returns: None.
    """
    if forwarder_state is not None:
        forwarder_state.note_resume_response(response)
        # Settle the model now so model_override reflects it from the first
        # tool call, not a turn later: a config.toml /model rewrite since the
        # last read wins, otherwise the resume response's model does.
        _refresh_model_from_config(bridge_dir, forwarder_state)
        _refresh_developer_instructions_from_config(bridge_dir, forwarder_state)
        _refresh_effort_from_config(bridge_dir, forwarder_state)
        await _sync_model_change(ap_client, session_id=session_id, forwarder_state=forwarder_state)
        # A fresh thread's subscription completes only once its first turn
        # starts, so that turn's ``turn/started`` is missed: mirror the
        # config.toml effort here too (an in-TUI ``/model`` effort change
        # before the first turn would otherwise never reach the composer).
        # Gated on a seen config effort: without one the unseeded baseline
        # would mirror a spurious ``None`` on every session. On a fresh
        # session this first sync posts the launch effort itself — a
        # redundant-but-harmless mirror of the value Omnigent launched
        # with, not a terminal change.
        if forwarder_state.last_config_effort is not None:
            await _sync_reasoning_effort_change(
                ap_client, session_id=session_id, forwarder_state=forwarder_state
            )
        await _sync_codex_approval_mode_change(
            ap_client, session_id=session_id, forwarder_state=forwarder_state
        )
        await _resync_background_work(
            codex_client,
            ap_client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            thread_id=thread_id,
            forwarder_state=forwarder_state,
        )
    # An excluded history is not evidence that a saved turn or shell finished.
    # Keep its recovery cursor until an authoritative lifecycle event arrives.
    if not replay_history:
        return
    if forwarder_state is not None and received_live_items:
        forwarder_state.resume_echo_thread_ids.add(thread_id)
    try:
        await _replay_resume_response(
            ap_client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            response=response,
            usage_coalescer=usage_coalescer,
            elicitation_tracker=elicitation_tracker,
            forwarder_state=forwarder_state,
            replay_from_turn_id=replay_from_turn_id,
        )
    finally:
        if forwarder_state is not None:
            forwarder_state.resume_echo_thread_ids.discard(thread_id)


def _event_indicates_thread_active(event: CodexMessage) -> bool:
    """
    Return whether an app-server notification implies the thread is now active.

    A fresh thread's rollout is only materialized once its first turn
    starts, so the subscription's ``thread/resume`` keeps failing until
    then. These notifications all imply a turn has begun (hence the
    rollout now exists), and — crucially — they reach a connection
    *without* a successful resume, so the forwarder's main loop can use
    them to release :func:`_subscribe_until_ready` from its parked wait:

    - any ``turn/*`` or ``item/*`` notification, and
    - ``thread/status/changed`` transitioning to an ``active`` status.

    :param event: A Codex JSON-RPC notification envelope.
    :returns: ``True`` if the event implies the thread became active.
    """
    method = event.get("method")
    if not isinstance(method, str):
        return False
    if method.startswith(("turn/", "item/")):
        return True
    if method == "thread/status/changed":
        params = event.get("params")
        status = params.get("status") if isinstance(params, dict) else None
        return isinstance(status, dict) and status.get("type") == "active"
    return False


def _is_thread_not_ready_error(exc: Exception) -> bool:
    """
    Return whether a subscription failure is Codex's fresh-thread not-ready gap.

    Covers the two transient states a freshly created thread passes through
    before its first turn populates the rollout: the rollout file is missing
    (``no rollout found for thread id``) or present-but-empty
    (``... rollout ... is empty``). Both are retryable — once a turn writes
    the rollout, ``thread/resume`` succeeds.

    :param exc: Exception raised by ``thread/resume``.
    :returns: ``True`` for either retryable not-ready state.
    """
    message = str(exc)
    if _NO_ROLLOUT_FRAGMENT in message:
        return True
    return "rollout" in message and _EMPTY_ROLLOUT_FRAGMENT in message


async def _replay_resume_response(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    response: CodexMessage,
    usage_coalescer: _SessionUsageCoalescer,
    elicitation_tracker: _CodexElicitationTaskTracker,
    forwarder_state: _CodexForwarderState | None = None,
    replay_from_turn_id: str | None = None,
) -> None:
    """
    Mirror message items returned by ``thread/resume``.

    Passes ``forwarder_state`` into each replayed event so the dedup gate
    in ``_handle_completed_item`` can skip items that the live stream
    already delivered.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id.
    :param bridge_dir: Native Codex bridge directory.
    :param response: Codex ``thread/resume`` response envelope.
    :param usage_coalescer: Token-usage coalescer for replayed
        app-server events.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param forwarder_state: Optional mutable state for dedup and
        sub-agent registration.
    :param replay_from_turn_id: Optional first turn to replay after an
        interrupted forwarder. Earlier acknowledged turns are skipped.
    :returns: None.
    """
    result = response.get("result")
    if not isinstance(result, dict):
        return
    thread = result.get("thread")
    if not isinstance(thread, dict):
        return
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return
    thread_id = thread.get("id")
    thread_id = thread_id if isinstance(thread_id, str) and thread_id else None
    replay_turns = _resume_turns_from(turns, replay_from_turn_id)
    async with _conversation_item_delivery_scope(session_id):
        for turn in replay_turns:
            if not isinstance(turn, dict):
                continue
            turn_id = _turn_id_from_payload(turn)
            items = turn.get("items")
            if not turn_id or not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                await _handle_event(
                    client,
                    session_id=session_id,
                    bridge_dir=bridge_dir,
                    event={
                        "method": (
                            "item/started"
                            if _user_shell_command(item) is not None
                            and item.get("status") == "inProgress"
                            else "item/completed"
                        ),
                        "params": {
                            "threadId": thread_id,
                            "turnId": turn_id,
                            "item": item,
                        },
                    },
                    usage_coalescer=usage_coalescer,
                    elicitation_tracker=elicitation_tracker,
                    expected_thread_id=thread_id,
                    forwarder_state=forwarder_state,
                )
        await _post_resume_turn_status(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            thread_id=thread_id,
            turns=turns,
            forwarder_state=forwarder_state,
            replay_from_turn_id=replay_from_turn_id,
        )


def _resume_turns_from(turns: list[object], replay_from_turn_id: str | None) -> list[object]:
    """Return the interrupted turn and every later Codex turn."""
    if replay_from_turn_id is None:
        return turns
    for index, turn in enumerate(turns):
        if isinstance(turn, dict) and _turn_id_from_payload(turn) == replay_from_turn_id:
            return turns[index:]
    _logger.warning(
        "Codex active turn %s missing from resume response; replaying all turns",
        replay_from_turn_id,
    )
    return turns


async def _post_resume_turn_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str | None,
    turns: list[object],
    forwarder_state: _CodexForwarderState | None = None,
    replay_from_turn_id: str | None = None,
) -> None:
    """
    Publish a missed lifecycle edge from explicit ``thread/resume`` turn state.

    A fresh thread cannot be subscribed until its first turn creates a rollout,
    so the forwarder can miss ``turn/started``. Reconcile the latest turn's
    explicit status while replay still owns delivery order, before queued live
    boundaries run. Transcript items alone do not establish activity.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id from the resume payload, e.g.
        ``"thread_123"``.
    :param turns: Raw Codex resume turn list.
    :param forwarder_state: Mutable forwarder state holding the turns whose
        failure was already posted, or ``None``.
    :param replay_from_turn_id: Persisted turn this subscription is recovering.
    :returns: None.
    """
    if thread_id is None:
        return
    edge = _resume_turn_status_edge_for_latest_turn(
        bridge_dir, thread_id, turns, replay_from_turn_id=replay_from_turn_id
    )
    if (
        edge is not None
        and _turn_failure_already_posted(forwarder_state, edge.turn_id)
        and edge.status != "failed"
    ):
        # A failure posted for this turn, such as a stopped goal's, stays the last word.
        return
    if (
        edge is not None
        and edge.status == "running"
        and edge.turn_id is not None
        and forwarder_state is not None
        and forwarder_state.running_reported_turn_id == edge.turn_id
    ):
        return
    if edge is not None and edge.turn_id is not None and edge.status != "running":
        recovered_turn = next(
            (
                turn
                for turn in turns
                if isinstance(turn, dict) and _turn_id_from_payload(turn) == edge.turn_id
            ),
            None,
        )
        await _finish_turn_reply(
            client,
            session_id,
            {"threadId": thread_id},
            turn_id=edge.turn_id,
            succeeded=(
                edge.status == "idle"
                and recovered_turn is not None
                and _omnigent_status_from_resume_turn(recovered_turn) == "idle"
                and _raw_turn_status(recovered_turn) == "completed"
            ),
            forwarder_state=forwarder_state,
        )
    published = await _post_turn_status_edge(client, session_id, edge)
    if edge is not None and edge.status == "failed" and forwarder_state is not None:
        # As for a live failed turn: a later goal failure must not replace its detail.
        forwarder_state.turn_failure_surfaced = True
    if published and edge is not None and edge.status == "running" and forwarder_state is not None:
        # The recovered first-item edge must not publish this turn's running again.
        forwarder_state.running_reported_turn_id = edge.turn_id


def _resume_turn_status_edge_for_latest_turn(
    bridge_dir: Path,
    thread_id: str,
    turns: list[object],
    *,
    replay_from_turn_id: str | None = None,
) -> _CodexTurnStatusEdge | None:
    """
    Return the Omnigent status represented by the latest resume turn.

    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id from the resume payload, e.g.
        ``"thread_123"``.
    :param turns: Raw Codex resume turn list.
    :param replay_from_turn_id: Persisted turn eligible for terminal idle backfill.
    :returns: Status edge when the latest turn has explicit lifecycle state and
        belongs to the bridge's current thread, or settles a recovery turn that
        a later listed turn superseded; otherwise ``None``.
    """
    state = read_bridge_state(bridge_dir)
    if state is None or state.thread_id != thread_id:
        return None
    for turn in reversed(turns):
        if not isinstance(turn, dict):
            continue
        turn_id = _turn_id_from_payload(turn)
        if turn_id is None:
            return None
        superseded_turn_id = None
        if state.active_turn_id is not None and state.active_turn_id != turn_id:
            # Codex runs turns in order, so a later listed turn proves the recovery turn ended.
            if state.active_turn_id != replay_from_turn_id or not any(
                isinstance(listed, dict) and _turn_id_from_payload(listed) == replay_from_turn_id
                for listed in turns
            ):
                return None
            superseded_turn_id = replay_from_turn_id
        status = _omnigent_status_from_resume_turn(turn)
        if status is None:
            return None
        # Fresh resume snapshots can report a just-started turn as terminal.
        # Only the matching recovery turn can settle through idle backfill.
        if status == "idle" and superseded_turn_id is not None:
            turn_id = superseded_turn_id
        elif status == "idle" and turn_id != replay_from_turn_id:
            return None
        update_active_turn_id(bridge_dir, turn_id if status == "running" else None)
        # Parity with the live path — surface ``turn.error`` (if any) that
        # forced this resume turn to ``failed``.
        error = _terminal_error_from_turn({"turn": turn})
        return _CodexTurnStatusEdge(
            status=status,
            turn_id=turn_id,
            source="thread/resume:turn-error" if error is not None else "thread/resume",
            error=error,
        )
    return None


def _omnigent_status_from_resume_turn(turn: _JsonObject) -> str | None:
    """
    Convert an explicit Codex resume turn status to Omnigent session status.

    Applies the same ``turn.error`` check as the live terminal path
    (:func:`_terminal_turn_status_edge`) so a resumed turn that carried an
    error maps to ``failed`` even if its recorded status is not — the
    resume-path side of the "silent success" fix.

    :param turn: Codex resume turn object, e.g.
        ``{"id": "turn_123", "status": "completed"}``.
    :returns: Omnigent status literal for explicit active or terminal turns,
        or ``None`` for unrecognized statuses.
    """
    # A ``turn.error`` forces ``failed`` regardless of the recorded status.
    if _terminal_error_from_turn({"turn": turn}) is not None:
        return "failed"
    status = _raw_turn_status(turn)
    if status == "inProgress":
        return "running"
    if status in {"completed", "interrupted", "cancelled", "canceled"}:
        return "idle"
    if status in {"failed", "errored"}:
        return "failed"
    return None


def _newest_resume_turn(turns: list[object]) -> _JsonObject | None:
    """
    Return the newest turn object in a Codex resume turn list.

    :param turns: Raw Codex resume turn list, oldest first.
    :returns: The last turn dict, or ``None`` when the list holds none.
    """
    for turn in reversed(turns):
        if isinstance(turn, dict):
            return turn
    return None


def _raw_turn_status(turn: _JsonObject) -> object:
    """
    Return a Codex turn's status literal, unwrapping the object form.

    :param turn: Codex turn object, e.g. ``{"id": "turn_123", "status":
        "completed"}`` or with ``{"status": {"type": "completed"}}``.
    :returns: The status value, e.g. ``"completed"``, or ``None`` when absent.
    """
    status = turn.get("status")
    if isinstance(status, dict):
        return status.get("type") or status.get("status")
    return status


def _latest_resume_turn_status(response: CodexMessage) -> str | None:
    """
    Return the Omnigent status of the newest turn in a ``thread/resume`` payload.

    :param response: Codex ``thread/resume`` (or ``thread/read``) response
        envelope.
    :returns: ``"idle"`` / ``"failed"`` when the newest turn is terminal,
        ``"running"`` when it is still active, or ``None`` when its status is
        unrecognized or the payload carries no turns.
    """
    result = response.get("result")
    thread = result.get("thread") if isinstance(result, dict) else None
    turns = thread.get("turns") if isinstance(thread, dict) else None
    turn = _newest_resume_turn(turns) if isinstance(turns, list) else None
    if turn is None:
        return None
    status = _omnigent_status_from_resume_turn(turn)
    if status is not None:
        return status
    return "running" if _raw_turn_status(turn) in _CODEX_ACTIVE_TURN_STATUSES else None


async def _handle_event(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    event: CodexMessage,
    usage_coalescer: _SessionUsageCoalescer,
    elicitation_tracker: _CodexElicitationTaskTracker,
    delta_coalescer: _OutputTextDeltaCoalescer | None = None,
    expected_thread_id: str | None = None,
    codex_client: CodexAppServerClient | None = None,
    forwarder_state: _CodexForwarderState | None = None,
    usage_frame_recorded: bool = False,
) -> None:
    """
    Forward one Codex app-server notification.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param event: Codex notification envelope.
    :param usage_coalescer: Coalescer for high-frequency usage
        notifications.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param delta_coalescer: Optional coalescer for high-frequency
        assistant text deltas.
    :param expected_thread_id: Current Codex thread id. When provided,
        events carrying a different ``threadId`` are stale and ignored.
    :param codex_client: Optional Codex app-server client. Required
        when ``event`` is a server-to-client request that needs a
        JSON-RPC response.
    :param forwarder_state: Optional mutable state for Plan-mode prompt
        synthesis and thread setting tracking.
    :param usage_frame_recorded: Whether a usage frame was already recorded in
        connection order before the event was queued on a child lane.
    :returns: None.
    """
    method = event.get("method")
    params = event.get("params")
    if not isinstance(method, str) or not isinstance(params, dict):
        return
    if forwarder_state is not None and _thread_started_is_subagent(event):
        child_thread_id = _thread_id_from_started_event(event)
        if child_thread_id is not None:
            forwarder_state.note_pending_child_thread(
                child_thread_id,
                _parent_thread_id_from_started_event(event),
            )
            forwarder_state.note_child_model(
                child_thread_id, params["thread"].get("model"), source="started"
            )
            _queue_child_model_sync(client, forwarder_state, child_thread_id)
        return
    if method == _CODEX_MCP_STARTUP_STATUS_METHOD:
        # MCP startup is bridge-level state, surfaced on the parent
        # session. The notification's ``threadId`` is nullable; a child
        # thread's startup (different id) is not mirrored.
        event_thread_id = _thread_id_from_params(params)
        if (
            event_thread_id is None
            or expected_thread_id is None
            or event_thread_id == expected_thread_id
        ):
            parent_session_id = (
                forwarder_state.parent_session_id
                if forwarder_state is not None and forwarder_state.parent_session_id is not None
                else session_id
            )
            await _handle_mcp_startup_status(
                client,
                session_id=parent_session_id,
                bridge_dir=bridge_dir,
                params=params,
            )
        return
    if method in _CODEX_THREAD_GOAL_METHODS:
        # Goal notifications reach every thread on the connection. Only the
        # forwarder's own thread drives the session's sidebar state.
        event_thread_id = _thread_id_from_params(params)
        if (
            forwarder_state is not None
            and event_thread_id is not None
            and event_thread_id == expected_thread_id
        ):
            parent_session_id = forwarder_state.parent_session_id or session_id
            await _handle_thread_goal_notification(
                client,
                session_id=parent_session_id,
                bridge_dir=bridge_dir,
                method=method,
                params=params,
                forwarder_state=forwarder_state,
            )
        return
    if _is_thread_idle_status_event(method, params) and _thread_id_from_params(params) in {
        None,
        expected_thread_id,
    }:
        # A completed turn proves MCP startup settled (codex defers turn
        # execution until the round ends) — resolve the synthesized round.
        # Not an exclusive handler: idle status also feeds the subscribe
        # release below, so fall through.
        await _settle_mcp_startup(
            client, session_id=session_id, bridge_dir=bridge_dir, reason="thread went idle"
        )
    if (
        method == "thread/tokenUsage/updated"
        and forwarder_state is not None
        and not usage_frame_recorded
    ):
        forwarder_state.note_usage_frame(params, expected_thread_id)
    await _reattach_descendant_thread(
        client,
        params,
        expected_thread_id=expected_thread_id,
        codex_client=codex_client,
        forwarder_state=forwarder_state,
    )
    # Resolve routing: parent thread, known child thread, or stale/ignored.
    route_session_id, is_child = _resolve_event_session(
        params, method, expected_thread_id, forwarder_state, fallback_session_id=session_id
    )
    if route_session_id is None:
        return
    event_state = forwarder_state
    event_bridge_dir = bridge_dir if not is_child else None
    child_usage_baseline: _UsageTotals | None = None
    if is_child and forwarder_state is not None:
        child_thread_id = _thread_id_from_params(params)
        assert child_thread_id is not None
        child_stream = forwarder_state.child_stream(client, child_thread_id, route_session_id)
        if not child_stream.accepts_event(method, params):
            return
        event_state = child_stream.state
        delta_coalescer = child_stream.delta_coalescer
        child_usage_baseline = forwarder_state.child_usage_baselines.get(child_thread_id)
    # First model-produced item settles the synthesized MCP startup round
    # mid-turn — codex defers turn execution until the round ends, so
    # assistant-side output proves startup is over before the idle edge.
    # Guarded by the state flag so only that first item pays the
    # bridge-file read; every later item in the session short-circuits.
    if (
        not is_child
        and (forwarder_state is None or not forwarder_state.mcp_startup_settled)
        and _is_model_output_item_event(method, params)
    ):
        await _settle_mcp_startup(
            client, session_id=session_id, bridge_dir=bridge_dir, reason="model output observed"
        )
        if forwarder_state is not None:
            forwarder_state.mcp_startup_settled = True
    # item/started: register collab-agent children early (before item/completed)
    # so live child events can be routed to the child session immediately.
    # Child discovery remains connection-wide; output state is per thread.
    if method == "item/started" and forwarder_state is not None:
        item = params.get("item")
        if isinstance(item, dict) and item.get("type") == _CODEX_COLLAB_AGENT_ITEM_TYPE:
            await _handle_collab_item(client, params, item, forwarder_state)
        elif isinstance(item, dict) and item.get("type") == _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE:
            await _handle_subagent_activity(client, params, item, forwarder_state)
        elif isinstance(item, dict) and item.get("type") == _CODEX_COMPACTION_ITEM_TYPE:
            # Compaction started mid-turn — show the spinner.
            await _post_compaction_status(
                client, route_session_id, "in_progress", forwarder_state=event_state
            )
        elif isinstance(item, dict) and item.get("type") == "agentMessage":
            # Post the turn's user message NOW — before the assistant's text
            # deltas start streaming. The live ``userMessage`` event can be
            # missed on a fresh thread (subscription lands after it fires);
            # if recovery waited until the assistant's ``item/completed``,
            # the deltas would stream into a transient assistant bubble that
            # renders ABOVE the still-pending user bubble until the turn
            # reconciles. Recovering at assistant-start commits the user
            # message first (it has already materialized in the rollout by
            # now), so the web UI renders the question above the reply. The
            # ``item/completed`` guard below remains the backstop for the
            # resume-backfill path, which replays only ``item/completed``.
            await _ensure_user_message_posted(client, route_session_id, params, event_state)
        elif isinstance(item, dict) and _user_shell_command(item) is not None:
            if await _post_user_shell_input(client, route_session_id, params, item):
                if event_state is not None and isinstance(item_id := item.get("id"), str):
                    event_state.started_user_shell_items.add(item_id)
        elif isinstance(item, dict) and item.get("type") == "commandExecution":
            await _post_started_tool_call(client, route_session_id, params, item, event_state)
        elif (
            isinstance(item, dict) and item.get("type") == "fileChange" and event_state is not None
        ):
            _note_started_file_change(event_state, params, item)
        return
    if method == _CODEX_FILE_CHANGE_PATCH_UPDATED_METHOD:
        if event_state is not None:
            _note_file_change_patch(event_state, params)
        return
    if method == _CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD:
        await _post_file_change_before_its_approval(client, route_session_id, event, event_state)
    if method == _CODEX_SERVER_REQUEST_RESOLVED_METHOD:
        # Resolve on the session the elicitation was published on (a child
        # thread when is_child), not the parent — otherwise a child-thread
        # approval card never flips for the web user watching the child.
        await elicitation_tracker.resolve_by_server_notification(
            client,
            session_id=route_session_id,
            params=params,
        )
        return
    if await _maybe_handle_codex_request(
        client,
        session_id=route_session_id,
        event=event,
        method=method,
        delta_coalescer=delta_coalescer,
        elicitation_tracker=elicitation_tracker,
        codex_client=codex_client,
        forwarder_state=event_state,
    ):
        return
    # Child token-usage events post to the child session through a per-event
    # coalescer, flushed immediately and seeded with the session model for
    # pricing and with the usage the child inherited at its fork.
    child_coalescer = (
        _SessionUsageCoalescer(
            client,
            route_session_id,
            model=event_state.model if event_state is not None else None,
            baseline=child_usage_baseline,
        )
        if is_child
        else None
    )
    if await _maybe_handle_turn_event(
        client,
        session_id=route_session_id,
        bridge_dir=event_bridge_dir,
        method=method,
        params=params,
        usage_coalescer=(child_coalescer if child_coalescer is not None else usage_coalescer),
        delta_coalescer=delta_coalescer,
        elicitation_tracker=elicitation_tracker,
        codex_client=codex_client,
        forwarder_state=event_state,
        on_status_edge=_child_turn_status_recorder(forwarder_state, params) if is_child else None,
    ):
        if child_coalescer is not None:
            await child_coalescer.flush()
        return
    if await _maybe_handle_delta_event(
        client,
        session_id=route_session_id,
        bridge_dir=event_bridge_dir,
        method=method,
        params=params,
        delta_coalescer=delta_coalescer,
        forwarder_state=event_state,
    ):
        return
    if method == "item/completed":
        item = params.get("item")
        # Nested-spawn registration uses the connection's complete child map.
        # Transcript dedup and partial text belong only to the routed child.
        item_state = (
            forwarder_state
            if isinstance(item, dict)
            and item.get("type")
            in {_CODEX_COLLAB_AGENT_ITEM_TYPE, _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE}
            else event_state
        )
        await _handle_completed_event(
            client,
            session_id=route_session_id,
            params=params,
            delta_coalescer=delta_coalescer,
            forwarder_state=item_state,
            bridge_dir=event_bridge_dir,
            file_observer_bridge_dir=bridge_dir,
        )
        if codex_client is not None:
            elicitation_tracker.start_async_question(
                client, session_id=route_session_id, params=params
            )
            await elicitation_tracker.close_async_questions_for_user_message(
                client, session_id=route_session_id, params=params
            )


def _child_turn_status_recorder(
    forwarder_state: _CodexForwarderState | None,
    params: _JsonObject,
) -> Callable[[_CodexTurnStatusEdge], None] | None:
    """
    Build a callback recording a child thread's own status edges on the state.

    Child turn events run without the parent's forwarder state, so this is
    how the child's authoritative lifecycle reaches
    ``child_turn_status_by_thread``.

    :param forwarder_state: Mutable state holding child-thread mappings.
    :param params: Codex notification params carrying the child ``threadId``.
    :returns: Recorder callback, or ``None`` when nothing can be recorded.
    """
    thread_id = _thread_id_from_params(params)
    if forwarder_state is None or thread_id is None:
        return None

    def record(edge: _CodexTurnStatusEdge) -> None:
        forwarder_state.note_child_turn_status(thread_id, edge.status)

    return record


def _resolve_event_session(
    params: _JsonObject,
    method: str,
    expected_thread_id: str | None,
    forwarder_state: _CodexForwarderState | None,
    *,
    fallback_session_id: str,
) -> tuple[str | None, bool]:
    """
    Resolve which Omnigent session should receive a Codex event.

    Returns ``(session_id, is_child)`` where ``session_id`` is ``None``
    when the event should be silently dropped (stale or unrecognized
    thread). ``is_child`` is ``True`` when the event belongs to a known
    Codex child thread rather than the parent.

    :param params: Codex notification params.
    :param method: Codex method value, e.g. ``"item/completed"``.
    :param expected_thread_id: Active parent Codex thread id, e.g.
        ``"thread_parent"``.
    :param forwarder_state: Optional state holding child-thread mappings.
    :param fallback_session_id: Parent session id used when
        ``forwarder_state`` has no ``parent_session_id`` (e.g. in tests
        that call ``_handle_event`` directly).
    :returns: ``(route_session_id, is_child)`` tuple.
    """
    event_thread_id = _thread_id_from_params(params)
    # Route to a known child session when the event targets a child thread.
    if forwarder_state is not None and event_thread_id is not None:
        child_session_id = forwarder_state.session_for_child_thread(event_thread_id)
        if child_session_id is not None:
            return child_session_id, True
    parent_session_id = (
        forwarder_state.parent_session_id
        if forwarder_state is not None and forwarder_state.parent_session_id is not None
        else fallback_session_id
    )
    # Approval requests from announced child threads must not be dropped just
    # because AP child-session registration is racing behind the request
    # frame. Unknown non-parent threads still hit the stale-thread guard below;
    # only ``thread/started`` events with ``source.subAgent.thread_spawn`` earn
    # this temporary parent routing.
    targets_unregistered_thread = (
        expected_thread_id is not None
        and event_thread_id is not None
        and event_thread_id != expected_thread_id
    )
    targets_pending_child_thread = (
        forwarder_state is not None
        and event_thread_id is not None
        and forwarder_state.is_pending_child_thread(event_thread_id, expected_thread_id)
    )
    if (
        method in _CODEX_ELICITATION_REQUEST_METHODS
        and targets_unregistered_thread
        and targets_pending_child_thread
    ):
        _logger.info(
            "Codex forwarder routed unregistered child-thread elicitation to parent: "
            "method=%s event_thread=%s active_thread=%s",
            method,
            event_thread_id,
            expected_thread_id,
        )
        return parent_session_id, False
    # Drop stale events for threads that are neither the parent nor a child.
    if _event_targets_different_thread(params, method, expected_thread_id):
        return None, False
    return parent_session_id, False


def _event_targets_different_thread(
    params: _JsonObject,
    method: str,
    expected_thread_id: str | None,
) -> bool:
    """
    Return whether an event belongs to a stale Codex thread.

    :param params: Codex notification params.
    :param method: Codex method value, e.g. ``"item/completed"``.
    :param expected_thread_id: Active Codex thread id, e.g.
        ``"thread_123"``.
    :returns: ``True`` when the event should be ignored as stale.
    """
    event_thread_id = _thread_id_from_params(params)
    if expected_thread_id is None or event_thread_id is None:
        return False
    if event_thread_id == expected_thread_id:
        return False
    _logger.info(
        "Codex forwarder ignored stale thread event: method=%s event_thread=%s active_thread=%s",
        method,
        event_thread_id,
        expected_thread_id,
    )
    return True


async def _maybe_handle_codex_request(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    event: CodexMessage,
    method: str,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    elicitation_tracker: _CodexElicitationTaskTracker,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
) -> bool:
    """
    Handle Codex server-to-client requests if this event is one.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: Codex notification/request envelope.
    :param method: Codex method value, e.g.
        ``"item/tool/requestUserInput"``.
    :param delta_coalescer: Optional text coalescer to flush before a
        blocking request.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param codex_client: Optional app-server client used to answer
        JSON-RPC requests.
    :param forwarder_state: Optional Plan-mode prompt state.
    :returns: ``True`` when the event was a request and needs no
        further dispatch.
    """
    if _is_codex_elicitation_request(event):
        if codex_client is None:
            _logger.warning(
                "Codex forwarder cannot answer elicitation request without app-server client: "
                "method=%s",
                method,
            )
            return True
        if delta_coalescer is not None:
            await delta_coalescer.flush()
        if forwarder_state is not None:
            _note_native_plan_implementation_prompt(forwarder_state, event)
        elicitation_tracker.start(
            client,
            codex_client,
            session_id=session_id,
            event=event,
        )
        return True
    if isinstance(event.get("id"), int | str) and isinstance(method, str):
        _logger.warning("Codex forwarder ignored unsupported server request: method=%s", method)
        return True
    return False


def _refresh_model_from_config(bridge_dir: Path, forwarder_state: _CodexForwarderState) -> None:
    """
    Update the forwarder's known model from config.toml and thread settings.

    Reads the ``model`` key an in-TUI ``/model`` writes via the shared
    :func:`~omnigent.harnesses.codex_native.bridge.read_codex_config_model` and stores
    the freshest value on ``forwarder_state.model`` so a following
    ``_sync_model_change`` mirrors it to Omnigent as ``model_override``. This
    mirror is a fallback to the codex hook, which stamps the live model onto
    the evaluation request at gate time; the gate prefers the hook's value.

    Precedence: a config.toml value that CHANGED since the last read wins
    (an in-TUI ``/model`` or the executor's mirror write — the freshest
    signal), and becomes the thread's model, so later unchanged reads keep
    it. The first read is the baseline, not a change. An unchanged
    config defers to the thread's own model when one was seen, from
    ``thread/resume`` or a live ``thread/settings/updated``: an
    Omnigent-initiated ``thread/settings/update`` switches the running
    thread without touching config.toml, so re-adopting the stale file
    would revert a routed model one turn after it applied, and a launch
    that pinned no model keeps the user's copied line, which Codex may not
    run. No-op when nothing is known, leaving the prior value.

    :param bridge_dir: The session's native-Codex bridge directory.
    :param forwarder_state: Mutable forwarder state whose ``model`` is
        updated in place.
    :returns: None.
    """
    config_model = read_codex_config_model(bridge_dir)
    config_changed = (
        forwarder_state.config_model_read
        and bool(config_model)
        and config_model != forwarder_state.last_config_model
    )
    forwarder_state.config_model_read = True
    if config_model:
        forwarder_state.last_config_model = config_model
    if config_changed:
        forwarder_state.model = config_model
        # The rewrite switched the thread, so later unchanged reads keep it.
        forwarder_state.settings_model = config_model
    elif forwarder_state.settings_model:
        forwarder_state.model = forwarder_state.settings_model
    elif config_model:
        forwarder_state.model = config_model


def _refresh_effort_from_config(bridge_dir: Path, forwarder_state: _CodexForwarderState) -> None:
    """
    Update the forwarder's known reasoning effort from ``config.toml``.

    Reads the ``model_reasoning_effort`` key an in-TUI ``/model`` writes (with
    no accompanying notification) so a following ``_sync_reasoning_effort_change``
    mirrors it to Omnigent — the event the server persists and echoes to the SPA
    so the chat composer's effort control tracks the terminal.

    Precedence mirrors ``_refresh_model_from_config``: a config.toml value that
    CHANGED since the last read wins (the in-TUI ``/model`` is the freshest
    signal); an unchanged file preserves the prior value, so a live
    ``thread/settings/updated`` effort is not rolled back by a stale re-read.
    No-op when config.toml carries no effort.

    The unchanged-file guard only protects a pushed effort within this
    ``forwarder_state``'s lifetime: a thread resume / reconnect builds a fresh
    state whose first read adopts whatever config.toml says. That is safe
    because config.toml is kept consistent for BOTH change sources — an in-TUI
    ``/model`` rewrites it natively, and an Omnigent-initiated (web composer)
    effort change mirrors into it via ``write_codex_config_effort`` on the
    ``thread/settings/update`` path — exactly as ``write_codex_config_model``
    does for the model.

    :param bridge_dir: The session's native-Codex bridge directory.
    :param forwarder_state: Mutable forwarder state whose ``effort`` is
        updated in place.
    :returns: None.
    """
    # Stat before reading, so a rewrite that races this read shows on the next pass.
    revision = codex_config_revision(bridge_dir)
    config_effort = read_codex_config_effort(bridge_dir)
    if revision is not None:
        previous_revision = forwarder_state.last_config_effort_revision
        forwarder_state.last_config_effort_revision = revision
        if config_effort and previous_revision is not None and previous_revision != revision:
            # Retry a failed immediate mirror even when the effort is unchanged.
            forwarder_state.posted_effort_known = False
    if not config_effort:
        return
    # Change is detected by VALUE, not file revision, so an ABA rewrite between
    # reads (config A -> live settings B -> terminal back to A) reads as
    # "unchanged" and the live B wins. Narrow race; the next real change heals it.
    if config_effort != forwarder_state.last_config_effort:
        forwarder_state.effort = config_effort
    forwarder_state.last_config_effort = config_effort


def _refresh_developer_instructions_from_config(
    bridge_dir: Path, forwarder_state: _CodexForwarderState
) -> None:
    """
    Update the forwarder's known ``developer_instructions`` from ``config.toml``.

    Read ``developer_instructions`` from config.toml and update ``forwarder_state``.
    PRESENT sets, ABSENT clears, UNREADABLE is a no-op (preserves prior value).

    :param bridge_dir: The session's native-Codex bridge directory.
    :param forwarder_state: Updated in place.
    """
    result = read_codex_config_developer_instructions_state(bridge_dir)
    if result.state is DeveloperInstructionsReadState.PRESENT:
        forwarder_state.developer_instructions = result.value
        forwarder_state.developer_instructions_known = True
    elif result.state is DeveloperInstructionsReadState.ABSENT:
        forwarder_state.developer_instructions = None
        forwarder_state.developer_instructions_known = True
    # UNREADABLE: no-op — preserve prior value.


async def _sync_model_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Mirror a Codex TUI ``/model`` switch to Omnigent (web picker + cost gate).

    The active model is recorded on ``forwarder_state.model`` by
    ``_refresh_model_from_config`` (read from ``config.toml``, the source of
    truth for codex — see ``read_codex_config_model``) at subscription and at
    each ``turn/started``, and also by ``thread/settings/updated`` when Codex
    emits one. When that differs from the last-mirrored ``posted_model``
    baseline, POST an
    ``external_model_change`` event so the Omnigent server persists
    ``conv.model_override`` — which keeps the web model dropdown in sync and
    lets the cost-budget policy re-evaluate against the new model. Codex
    model ids are stable per model (unlike Claude's per-turn concrete id),
    so the raw id is posted as-is. Best-effort: a failed post leaves the
    baseline unchanged so the next settings update retries.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param forwarder_state: Mutable forwarder state carrying the current
        model and the last-mirrored baseline.
    :returns: None.
    """
    model = forwarder_state.model
    if not model or model == forwarder_state.posted_model:
        return
    response = await _post_session_event(
        client,
        session_id,
        event_type="external_model_change",
        data={"model": model},
    )
    _log_failed_session_event_post("external_model_change", response)
    if response is not None and response.status_code < 400:
        forwarder_state.posted_model = model


async def _sync_reasoning_effort_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Mirror Codex's active reasoning effort to Omnigent session metadata.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param forwarder_state: Mutable forwarder state carrying the current
        Codex effort and last-mirrored baseline.
    :returns: None.
    """
    effort = forwarder_state.effort
    if forwarder_state.posted_effort_known and effort == forwarder_state.posted_effort:
        return
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_REASONING_EFFORT_CHANGE_TYPE,
        data={"reasoning_effort": effort},
    )
    _log_failed_session_event_post(_EXTERNAL_REASONING_EFFORT_CHANGE_TYPE, response)
    if response is not None and response.status_code < 400:
        forwarder_state.posted_effort = effort
        forwarder_state.posted_effort_known = True


async def _sync_codex_collaboration_mode_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Mirror Codex's active collaboration mode kind to Omnigent labels.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param forwarder_state: Mutable forwarder state carrying the current
        Codex collaboration mode and last-mirrored baseline.
    :returns: None.
    """
    mode = forwarder_state.collaboration_mode
    if not mode or mode == forwarder_state.posted_collaboration_mode:
        return
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE,
        data={"mode": mode},
    )
    _log_failed_session_event_post(_EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE, response)
    if response is not None and response.status_code < 400:
        forwarder_state.posted_collaboration_mode = mode


async def _sync_codex_approval_mode_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """Mirror Codex ``/permissions`` changes into session metadata.

    Posts two things the server persists differently: ``terminal_launch_args``
    (the create/fork/resume vocabulary) and ``approval_mode`` (the runtime
    ``/permissions`` preset that drives the web read-back label + live picker).
    """
    args = forwarder_state.terminal_launch_args
    preset = forwarder_state.approval_preset
    args_changed = args is not None and args != forwarder_state.posted_terminal_launch_args
    preset_changed = preset is not None and preset != forwarder_state.posted_approval_preset
    if not args_changed and not preset_changed:
        return
    data: _JsonObject = {}
    if args is not None:
        data["terminal_launch_args"] = args
    if preset is not None:
        data["approval_mode"] = preset
    response = await _post_session_event(
        client,
        session_id,
        event_type="external_codex_approval_mode_change",
        data=data,
    )
    _log_failed_session_event_post("external_codex_approval_mode_change", response)
    if response is not None and response.status_code < 400:
        if args is not None:
            forwarder_state.posted_terminal_launch_args = list(args)
        if preset is not None:
            forwarder_state.posted_approval_preset = preset


async def _sync_background_work_running(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Mirror the work on the forwarder's thread that outlives its turn.

    The sidebar shows such a session as working without changing its turn
    status, and the composer lists its running background terminals. Each
    value is posted only when it differs from the last one accepted on this
    connection, so the first sync always reaches the server.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param forwarder_state: Mutable forwarder state holding the goal status,
        the terminal list and the last-posted values.
    :returns: None.
    """
    async with forwarder_state.background_work_lock:
        if forwarder_state.background_work_unsupported:
            return
        # Read under the lock: a sync that waited posts the state as it is now.
        running = forwarder_state.background_work_running()
        tasks = forwarder_state.background_terminals
        data: _JsonObject = {}
        # An unread goal may still be active, so only a running terminal is news.
        if running != forwarder_state.posted_background_work_running and (
            running or not forwarder_state.goal_unknown
        ):
            data["running"] = running
        if (
            tasks is not None
            and not forwarder_state.background_tasks_unsupported
            and tasks != forwarder_state.posted_background_tasks
        ):
            data["background_task_count"] = len(tasks)
            data["background_tasks"] = tasks
        if not data:
            return
        response = await _post_session_event(
            client,
            session_id,
            event_type=_EXTERNAL_BACKGROUND_WORK_TYPE,
            data=data,
        )
        if (
            response is not None
            and response.status_code == 400
            and "Unknown event type" in response.text
        ):
            # The server predates the sidebar flag, so no later post can succeed.
            log_info_once(_logger, "Omnigent server does not accept external_background_work")
            forwarder_state.background_work_unsupported = True
            return
        if (
            response is not None
            and response.status_code == 400
            and "running" not in data
            and "requires data.running" in response.text
        ):
            # The server predates the composer list, so only flag changes can reach it.
            log_info_once(_logger, "Omnigent server does not accept background terminal lists")
            forwarder_state.background_tasks_unsupported = True
            return
        _log_failed_session_event_post(_EXTERNAL_BACKGROUND_WORK_TYPE, response)
        if response is not None and response.status_code < 400:
            if "running" in data:
                forwarder_state.posted_background_work_running = running
            if tasks is not None and "background_task_count" in data:
                forwarder_state.posted_background_tasks = tasks


async def _read_thread_goal(
    codex_client: CodexAppServerClient,
    *,
    thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Read the thread's goal after a (re)subscription.

    Codex sends goal notifications only when a goal changes, so a reconnected
    forwarder reads the current goal. A Codex build without goals rejects the
    request, and its threads have no goal. Any other failure, or a read with
    no answer in time, keeps the goal status the forwarder last saw.

    :param codex_client: Connected Codex app-server client.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param forwarder_state: Mutable forwarder state holding the goal status.
    :returns: None.
    """
    response: CodexMessage = {}
    updates = forwarder_state.goal_updates
    try:
        response = await asyncio.wait_for(
            codex_client.request(_CODEX_THREAD_GOAL_GET_METHOD, {"threadId": thread_id}),
            timeout=_THREAD_GOAL_READ_TIMEOUT_SECONDS,
        )
    except CodexAppServerResponseError as exc:
        if not codex_rejects_request_method(exc, _CODEX_THREAD_GOAL_GET_METHOD):
            _logger.warning("Codex thread goal read failed", exc_info=True)
            forwarder_state.goal_unknown = True
            return
        log_info_once(
            _logger, "Codex app-server has no thread goals; treating the thread as goal-free"
        )
    except Exception:  # the goal status is kept when the read fails.
        _logger.warning("Codex thread goal read failed", exc_info=True)
        forwarder_state.goal_unknown = True
        return
    if forwarder_state.goal_updates != updates:
        # A goal notification arrived during the read and already synced newer state.
        return
    forwarder_state.goal_unknown = False
    result = response.get("result")
    goal = result.get("goal") if isinstance(result, dict) else None
    status = goal.get("status") if isinstance(goal, dict) else None
    forwarder_state.goal_status = status if isinstance(status, str) else None
    if forwarder_state.goal_status not in _GOAL_STOPPED_FAILURE_OUTPUT:
        forwarder_state.goal_stop_surfaced = False


async def _resync_background_work(
    codex_client: CodexAppServerClient,
    ap_client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Read the thread's goal and background terminals after a (re)subscription.

    Posts the flag once. With a turn active, that turn's terminal event settles
    the terminals, so only the goal is posted here.

    :param codex_client: Connected Codex app-server client.
    :param ap_client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param forwarder_state: Mutable forwarder state for the connection.
    :returns: None.
    """
    await _read_thread_goal(codex_client, thread_id=thread_id, forwarder_state=forwarder_state)
    if _bridge_turn_is_active(bridge_dir):
        await _sync_background_work_running(
            ap_client, session_id=session_id, forwarder_state=forwarder_state
        )
        return
    await _track_background_terminals(
        ap_client,
        codex_client,
        session_id=session_id,
        bridge_dir=bridge_dir,
        thread_id=thread_id,
        forwarder_state=forwarder_state,
    )


async def _list_background_terminals(
    codex_client: CodexAppServerClient, thread_id: str
) -> list[_JsonObject]:
    """
    Return every background terminal of a thread, following the listing's pages.

    :param codex_client: Connected Codex app-server client.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :returns: The terminals as Codex lists them, e.g.
        ``[{"processId": "1234", "command": "npm run dev", "cwd": "/repo"}]``.
    """
    terminals: list[_JsonObject] = []
    params: _JsonObject = {"threadId": thread_id}
    while True:
        response = await codex_client.request(_CODEX_BACKGROUND_TERMINALS_LIST_METHOD, params)
        result = response.get("result")
        page = result.get("data") if isinstance(result, dict) else None
        if isinstance(page, list):
            terminals.extend(terminal for terminal in page if isinstance(terminal, dict))
        cursor = result.get("nextCursor") if isinstance(result, dict) else None
        if not isinstance(cursor, str) or not cursor:
            return terminals
        params = {"threadId": thread_id, "cursor": cursor}


def _background_terminal_tasks(terminals: list[_JsonObject]) -> list[_JsonObject]:
    """
    Turn listed background terminals into the composer's background-task rows.

    :param terminals: Terminals from ``thread/backgroundTerminals/list``.
    :returns: One row per terminal, e.g. ``[{"id": "1234", "command": "npm run dev"}]``.
    """
    tasks: list[_JsonObject] = []
    for terminal in terminals:
        task: _JsonObject = {}
        if isinstance(terminal.get("processId"), str):
            task["id"] = terminal["processId"]
        if isinstance(terminal.get("command"), str):
            task["command"] = terminal["command"]
        tasks.append(task)
    return tasks


async def _refresh_background_terminals(
    ap_client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    session_id: str,
    thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> bool:
    """
    List the thread's background terminals once and post the flag and the list.

    A failed listing keeps the last known terminal state, and polling goes on
    while that state has a terminal running. A Codex build that rejects the
    listing is asked once per connection, then never again.

    :param ap_client: HTTP client for Omnigent event posts.
    :param codex_client: Connected Codex app-server client.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param forwarder_state: Mutable forwarder state holding the terminal state.
    :returns: ``True`` when a terminal is still running, or was before a
        failed listing, so the caller should list again.
    """
    keep_listing = False
    if forwarder_state.background_terminals_supported:
        try:
            terminals = await asyncio.wait_for(
                _list_background_terminals(codex_client, thread_id),
                timeout=_BACKGROUND_TERMINAL_LIST_TIMEOUT_SECONDS,
            )
        except CodexAppServerResponseError as exc:
            if codex_rejects_request_method(exc, _CODEX_BACKGROUND_TERMINALS_LIST_METHOD):
                forwarder_state.background_terminals_supported = False
                forwarder_state.background_terminals = None
                log_info_once(
                    _logger,
                    "Codex app-server cannot list background terminals; "
                    "they do not keep sessions working",
                )
            else:
                _logger.warning("Codex background terminal listing failed", exc_info=True)
                keep_listing = forwarder_state.has_background_terminals
        except Exception:  # the last known terminal state is kept.
            _logger.warning("Codex background terminal listing failed", exc_info=True)
            keep_listing = forwarder_state.has_background_terminals
        else:
            forwarder_state.background_terminals = _background_terminal_tasks(terminals)
            keep_listing = forwarder_state.has_background_terminals
    await _sync_background_work_running(
        ap_client, session_id=session_id, forwarder_state=forwarder_state
    )
    return keep_listing


async def _poll_background_terminals(
    ap_client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Re-list background terminals until none is left or a turn starts.

    :param ap_client: HTTP client for Omnigent event posts.
    :param codex_client: Connected Codex app-server client.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory; a turn in progress stops
        the polling.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param forwarder_state: Mutable forwarder state for the connection.
    :returns: None. Ends on its own, or when a turn start or shutdown cancels it.
    """
    while True:
        await _sleep(_BACKGROUND_TERMINAL_POLL_SECONDS)
        if _bridge_turn_is_active(bridge_dir):
            return
        if not await _refresh_background_terminals(
            ap_client,
            codex_client,
            session_id=session_id,
            thread_id=thread_id,
            forwarder_state=forwarder_state,
        ):
            return


async def _track_background_terminals(
    ap_client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    List background terminals now that a turn has settled, and keep listing while any run.

    Replaces a polling task left by an earlier settled turn.

    :param ap_client: HTTP client for Omnigent event posts.
    :param codex_client: Connected Codex app-server client.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param forwarder_state: Mutable forwarder state for the connection.
    :returns: None.
    """
    forwarder_state.cancel_background_terminal_poll()
    if not await _refresh_background_terminals(
        ap_client,
        codex_client,
        session_id=session_id,
        thread_id=thread_id,
        forwarder_state=forwarder_state,
    ):
        return
    # Another listing may have started a poll while this one awaited; keep one.
    forwarder_state.cancel_background_terminal_poll()
    forwarder_state.background_terminal_poll = asyncio.create_task(
        _poll_background_terminals(
            ap_client,
            codex_client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            thread_id=thread_id,
            forwarder_state=forwarder_state,
        ),
        name="codex-native-background-terminals",
    )


async def _handle_thread_goal_notification(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    method: str,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Mirror a goal update on the forwarder's thread to the sidebar.

    An active goal keeps the session working between Codex's turns. A goal
    Codex stopped for a usage or token-budget limit surfaces as one failure,
    unless the current turn already reported a failure.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory, for the turn running now.
    :param method: ``"thread/goal/updated"`` or ``"thread/goal/cleared"``.
    :param params: Codex goal notification params.
    :param forwarder_state: Mutable forwarder state holding the goal status.
    :returns: None.
    """
    status: str | None = None
    if method != _CODEX_THREAD_GOAL_CLEARED_METHOD:
        goal = params.get("goal")
        raw_status = goal.get("status") if isinstance(goal, dict) else None
        status = raw_status if isinstance(raw_status, str) else None
    forwarder_state.goal_status = status
    forwarder_state.goal_updates += 1
    forwarder_state.goal_unknown = False
    await _sync_background_work_running(
        client, session_id=session_id, forwarder_state=forwarder_state
    )
    failure_output = _GOAL_STOPPED_FAILURE_OUTPUT.get(status) if status is not None else None
    if failure_output is None:
        # A goal that runs again can stop again, and that stop is reported too.
        forwarder_state.goal_stop_surfaced = False
        return
    if forwarder_state.goal_stop_surfaced:
        return
    forwarder_state.goal_stop_surfaced = True
    # A resume replay still in flight would otherwise post its older turn state after this.
    async with _conversation_item_delivery_scope(session_id):
        if forwarder_state.turn_failure_surfaced:
            return
        turn_id = _turn_id_from_payload(params)
        if turn_id is None:
            # Codex may leave the turn out; the failure then belongs to the turn running now.
            bridge_state = read_bridge_state(bridge_dir)
            turn_id = bridge_state.active_turn_id if bridge_state is not None else None
        if turn_id is not None:
            # The turn's own terminal boundary must not replace this failure with idle.
            forwarder_state.surfaced_terminal_error_turns.add(turn_id)
        else:
            # The turn's start was missed, so its boundary is recognized when it arrives.
            forwarder_state.goal_failure_awaits_turn = True
        forwarder_state.turn_failure_surfaced = True
        await _post_status(
            client,
            session_id,
            "failed",
            response_id=_response_id(_params_with_turn_id({}, turn_id)) if turn_id else None,
            output=failure_output,
        )
        await forwarder_state.forget_posted_terminals()


async def _clear_superseded_background_work(
    client: httpx.AsyncClient,
    session_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Clear the sidebar flag and terminal list of the session a ``/clear`` superseded.

    The forwarder stops following that session's thread after rotation, so
    nothing else would clear what it had posted there.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Superseded Omnigent conversation id, e.g. ``"conv_old"``.
    :param forwarder_state: Mutable forwarder state holding the last-posted values.
    :returns: None.
    """
    # Waits for a post still in flight to the superseded session.
    async with forwarder_state.background_work_lock:
        data: _JsonObject = {}
        if forwarder_state.posted_background_work_running is True:
            data["running"] = False
        if forwarder_state.posted_background_tasks:
            data["background_task_count"] = 0
        if not data:
            return
        response = await _post_session_event(
            client,
            session_id,
            event_type=_EXTERNAL_BACKGROUND_WORK_TYPE,
            data=data,
        )
        _log_failed_session_event_post(_EXTERNAL_BACKGROUND_WORK_TYPE, response)


async def _maybe_fail_turn_on_certificate_failure(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    params: _JsonObject,
    usage_coalescer: _SessionUsageCoalescer,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
) -> bool:
    """
    Fail a turn Codex keeps retrying when its launcher reported a bad TLS certificate.

    Codex never ends such a turn on its own, so the forwarder interrupts it and
    surfaces the launcher's certificate cause and the next step as the failure.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``error`` notification params carrying ``willRetry``.
    :param usage_coalescer: Token-usage coalescer flushed with the failure.
    :param delta_coalescer: Optional text-delta coalescer flushed first.
    :param codex_client: Optional app-server client used to interrupt the turn.
    :param forwarder_state: Optional forwarder state for per-turn deduplication.
    :returns: ``True`` when the turn was failed, or already had been.
    """
    if not is_connection_retry(params):
        return False
    failure = read_certificate_failure(bridge_dir)
    if failure is None:
        return False
    turn_id = _turn_id_from_payload(params)
    if forwarder_state is None or turn_id is None:
        # Without per-turn state the failure could be posted once per retry and
        # the interrupt's own boundary could flip it back to idle; leave the
        # retry to Codex.
        _logger.info(
            "Codex forwarder cannot fail retrying turn on certificate failure "
            "without turn state: turn_id=%s",
            turn_id,
        )
        return False
    if turn_id in forwarder_state.surfaced_terminal_error_turns:
        return True
    forwarder_state.surfaced_terminal_error_turns.add(turn_id)
    forwarder_state.turn_failure_surfaced = True
    thread_id = _thread_id_from_params(params)
    if codex_client is not None and thread_id is not None:
        try:
            await codex_client.request(
                "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}
            )
        except Exception:  # the failure is surfaced either way.
            _logger.warning(
                "Codex turn interrupt after a certificate failure failed", exc_info=True
            )
    clear_active_turn_id_if_matches(bridge_dir, turn_id)
    _logger.warning(
        "Codex forwarder failing turn on launcher certificate failure: turn_id=%s evidence=%s",
        turn_id,
        failure.evidence,
    )
    model = forwarder_state.model
    async with _conversation_item_delivery_scope(session_id):
        if delta_coalescer is not None:
            await delta_coalescer.flush()
        await _post_turn_status_edge(
            client,
            session_id,
            _CodexTurnStatusEdge(
                status="failed",
                turn_id=turn_id,
                source="error:certificate",
                error=_CodexTerminalError(
                    message=(
                        f"{certificate_failure_message(failure, model=model)}\n\n"
                        f"{CERTIFICATE_REMEDIATION}"
                    ),
                    kind=_CODEX_ERROR_KIND_GENERIC,
                ),
            ),
        )
        await usage_coalescer.flush()
    await forwarder_state.forget_posted_terminals()
    return True


async def _maybe_handle_turn_event(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
    usage_coalescer: _SessionUsageCoalescer,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    elicitation_tracker: _CodexElicitationTaskTracker,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
    on_status_edge: Callable[[_CodexTurnStatusEdge], None] | None = None,
) -> bool:
    """
    Handle turn/thread-level Codex events.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param method: Codex method value, e.g. ``"turn/started"``.
    :param params: Codex notification params.
    :param usage_coalescer: Token-usage coalescer.
    :param delta_coalescer: Optional text-delta coalescer.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param codex_client: Optional app-server client for Plan prompts.
    :param forwarder_state: Optional forwarder state.
    :param on_status_edge: Optional callback for an observed native status edge.
    :returns: ``True`` when this event was handled.
    """
    if method == "error":
        if params.get("willRetry") is True:
            _logger.info(
                "Codex forwarder observed retryable turn error: turn_id=%s",
                _turn_id_from_payload(params),
            )
            if bridge_dir is not None:
                await _maybe_fail_turn_on_certificate_failure(
                    client,
                    session_id=session_id,
                    bridge_dir=bridge_dir,
                    params=params,
                    usage_coalescer=usage_coalescer,
                    delta_coalescer=delta_coalescer,
                    codex_client=codex_client,
                    forwarder_state=forwarder_state,
                )
            return True
        async with _conversation_item_delivery_scope(session_id):
            if delta_coalescer is not None:
                await delta_coalescer.flush()
            error = _terminal_error_from_notification(params)
            if error is None:
                _logger.warning("Codex forwarder ignored malformed error notification")
                return True
            turn_id = _turn_id_from_payload(params)
            if not _claim_standalone_turn_failure(
                session_id=session_id,
                bridge_dir=bridge_dir,
                params=params,
                turn_id=turn_id,
                error=error,
                forwarder_state=forwarder_state,
            ):
                return True
            compaction_model: str | None = None
            selected_model = forwarder_state.model if forwarder_state is not None else None
            if (
                bridge_dir is not None
                and selected_model
                and forwarder_state is not None
                and forwarder_state.compaction_status_posted == "in_progress"
            ):
                try:
                    compaction_model = await asyncio.to_thread(
                        _failed_compaction_model, bridge_dir, selected_model
                    )
                except Exception:  # the failure still posts, undiagnosed.
                    _logger.warning("Could not read the Codex rollout's last model", exc_info=True)
            edge = _CodexTurnStatusEdge(
                status="failed",
                turn_id=turn_id,
                source="error",
                error=error,
                compaction_model=compaction_model,
                selected_model=selected_model if compaction_model else None,
            )
            if on_status_edge is not None:
                on_status_edge(edge)
            await _post_turn_status_edge(client, session_id, edge)
            await usage_coalescer.flush()
        if forwarder_state is not None:
            await forwarder_state.forget_posted_terminals()
        return True
    if method == _CODEX_HOOK_COMPLETED_METHOD:
        run = _hook_run_from_params(params)
        error = _terminal_error_from_hook_run(run, bridge_dir=bridge_dir, session_id=session_id)
        if error is None:
            return True
        async with _conversation_item_delivery_scope(session_id):
            if delta_coalescer is not None:
                await delta_coalescer.flush()
            turn_id = _turn_id_from_payload(params)
            if not _claim_standalone_turn_failure(
                session_id=session_id,
                bridge_dir=bridge_dir,
                params=params,
                turn_id=turn_id,
                error=error,
                forwarder_state=forwarder_state,
            ):
                return True
            await _post_turn_status_edge(
                client,
                session_id,
                _CodexTurnStatusEdge(
                    status="failed",
                    turn_id=turn_id,
                    source=f"{method}:{run.get('status')}",
                    error=error,
                ),
            )
            await usage_coalescer.flush()
        if forwarder_state is not None:
            await forwarder_state.forget_posted_terminals()
        return True
    if method == "turn/started":
        async with _conversation_item_delivery_scope(session_id):
            if delta_coalescer is not None:
                await delta_coalescer.flush()
            published = await _handle_turn_started(
                client, session_id, bridge_dir, params, on_status_edge=on_status_edge
            )
            if forwarder_state is not None and bridge_dir is not None:
                if published:
                    forwarder_state.running_reported_turn_id = _turn_id_from_payload(
                        params.get("turn")
                    ) or _turn_id_from_payload(params)
                # A new turn opens a fresh reasoning block: the next reasoning
                # delta must emit ``response.reasoning.started`` again.
                forwarder_state.reasoning_stream_item_id = None
                forwarder_state.turn_failure_surfaced = False
                forwarder_state.goal_failure_awaits_turn = False
                # The running turn reports the session's state until it ends.
                forwarder_state.cancel_background_terminal_poll()
                # An in-TUI ``/model`` switch writes config.toml (the cost-policy
                # source of truth) but emits no notification. Re-read it at turn
                # start so a switch made since the last turn lands ``model_override``
                # on Omnigent before this turn's first tool call reaches the cost gate.
                _refresh_model_from_config(bridge_dir, forwarder_state)
                _refresh_developer_instructions_from_config(bridge_dir, forwarder_state)
                _refresh_effort_from_config(bridge_dir, forwarder_state)
                await _sync_model_change(
                    client, session_id=session_id, forwarder_state=forwarder_state
                )
                # Only sync once config.toml has revealed an effort: without one the
                # unseeded baseline would mirror a spurious ``None`` on every session.
                # A fresh session's first turn/started posts the launch effort itself
                # (baseline ``None`` → changed) — redundant but harmless, not the
                # terminal-change path.
                if forwarder_state.last_config_effort is not None:
                    await _sync_reasoning_effort_change(
                        client,
                        session_id=session_id,
                        forwarder_state=forwarder_state,
                    )
        return True
    if method in {"turn/completed", "turn/failed"}:
        await _handle_terminal_turn_boundary(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            method=method,
            params=params,
            usage_coalescer=usage_coalescer,
            delta_coalescer=delta_coalescer,
            elicitation_tracker=elicitation_tracker,
            codex_client=codex_client,
            forwarder_state=forwarder_state,
            on_status_edge=on_status_edge,
        )
        return True
    if method == "thread/tokenUsage/updated":
        _handle_usage_update(usage_coalescer, params, forwarder_state)
        # Flush immediately so the web UI cost badge updates live mid-turn.
        # Codex emits these only every few seconds; the coalescer dedups, so the
        # turn-boundary flush becomes a cheap no-op.
        await usage_coalescer.flush()
        return True
    if method == "thread/settings/updated":
        if forwarder_state is not None:
            forwarder_state.note_thread_settings_updated(params)
            await _sync_model_change(
                client, session_id=session_id, forwarder_state=forwarder_state
            )
            await _sync_reasoning_effort_change(
                client, session_id=session_id, forwarder_state=forwarder_state
            )
            await _sync_codex_collaboration_mode_change(
                client, session_id=session_id, forwarder_state=forwarder_state
            )
            await _sync_codex_approval_mode_change(
                client, session_id=session_id, forwarder_state=forwarder_state
            )
        return True
    if method == "turn/plan/updated":
        if delta_coalescer is not None:
            await delta_coalescer.flush()
        await _handle_turn_plan_updated(client, session_id, params)
        return True
    if method == _CODEX_THREAD_COMPACTED_METHOD:
        # Codex finished compacting the thread's context window.
        await _post_compaction_status(
            client, session_id, "completed", forwarder_state=forwarder_state
        )
        if forwarder_state is None or not forwarder_state.compaction_item_persisted:
            try:
                await _persist_codex_compaction_item(
                    client, session_id=session_id, bridge_dir=bridge_dir
                )
            except Exception as exc:
                _logger.warning(
                    "Failed to persist codex compaction item for %s: %s",
                    session_id,
                    _compaction_persist_failure_reason(exc),
                    exc_info=True,
                )
            else:
                if forwarder_state is not None:
                    forwarder_state.compaction_item_persisted = True
        return True
    if method == "turn/diff/updated":
        _handle_turn_diff_updated(params, forwarder_state)
        return True
    if _is_thread_system_error_event(method, params):
        await _handle_thread_system_error(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            forwarder_state=forwarder_state,
        )
        return True
    return False


async def _maybe_handle_delta_event(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    forwarder_state: _CodexForwarderState | None,
) -> bool:
    """
    Handle Codex streaming delta events.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param method: Codex method value, e.g.
        ``"item/agentMessage/delta"``.
    :param params: Codex notification params.
    :param delta_coalescer: Text-delta coalescer required for delta
        events.
    :param forwarder_state: Optional forwarder state used to recover a
        missed user message before streaming recovered assistant deltas.
    :returns: ``True`` when this event was a delta event.
    :raises RuntimeError: If a delta event arrives without a text
        coalescer.
    """
    if method == "item/agentMessage/delta":
        if delta_coalescer is None:
            raise RuntimeError("Codex assistant delta handling requires a text-delta coalescer")
        await _handle_agent_message_delta(
            client,
            session_id,
            bridge_dir,
            params,
            delta_coalescer,
            forwarder_state,
        )
        return True
    if method == "item/plan/delta":
        if delta_coalescer is None:
            raise RuntimeError("Codex plan delta handling requires a text-delta coalescer")
        await _handle_plan_delta(
            client,
            session_id,
            bridge_dir,
            params,
            delta_coalescer,
            forwarder_state,
        )
        return True
    if method == "item/commandExecution/outputDelta":
        if delta_coalescer is None:
            raise RuntimeError(
                "Codex command-output delta handling requires a text-delta coalescer"
            )
        call_id = _item_id_from_delta_params(params)
        delta = params.get("delta")
        if not isinstance(call_id, str) or not call_id:
            _logger.warning("Codex command output delta missing item id")
            return True
        if not isinstance(delta, str):
            _logger.warning("Codex command output delta missing string delta: call_id=%s", call_id)
            return True
        if forwarder_state is not None and call_id in forwarder_state.started_user_shell_items:
            # A user shell command has no tool call to stream into; its output
            # is mirrored whole when the item completes.
            return True
        turn_id = _turn_id_from_payload(params)
        if bridge_dir is not None and not _is_active_turn_delta(bridge_dir, turn_id):
            _logger.info("Codex forwarder ignored stale command output delta: turn_id=%s", turn_id)
            return True
        await delta_coalescer.append_tool_output(delta, call_id=call_id)
        return True
    if method in {"item/reasoning/textDelta", "item/reasoning/summaryTextDelta"}:
        if delta_coalescer is None:
            raise RuntimeError("Codex reasoning delta handling requires a text-delta coalescer")
        await _handle_reasoning_delta(params, delta_coalescer, forwarder_state)
        return True
    return False


def _claim_standalone_turn_failure(
    *,
    session_id: str,
    bridge_dir: Path | None,
    params: _JsonObject,
    turn_id: str | None,
    error: _CodexTerminalError,
    forwarder_state: _CodexForwarderState | None,
) -> bool:
    """
    Claim a turn failure reported ahead of the turn's own boundary.

    Codex's standalone ``error`` notification and a prompt-halting hook run both
    precede a ``turn/completed`` that looks clean. Recording the turn in
    ``surfaced_terminal_error_turns`` lets :func:`_prepare_terminal_turn_event`
    suppress that later boundary instead of flipping the session back to ``idle``.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory, or ``None`` for a child thread.
    :param params: Codex notification params carrying the thread id.
    :param turn_id: Codex turn id the failure belongs to, e.g. ``"turn_abc123"``.
    :param error: The failure about to be posted; a safety refusal also marks
        the turn for :data:`_CodexForwarderState.safety_blocked_turns`.
    :param forwarder_state: Optional forwarder state used to dedupe the turn.
    :returns: ``True`` when the caller should post the failure; ``False`` when it
        duplicates a surfaced failure or belongs to a stale or ambiguous turn.
    """
    if forwarder_state is None:
        return True
    if turn_id in forwarder_state.surfaced_terminal_error_turns:
        _logger.info("Codex forwarder ignored duplicate terminal error: turn_id=%s", turn_id)
        return False
    # Child threads have no on-disk bridge to correlate against.
    if bridge_dir is not None and (
        turn_id is None
        or (
            not clear_active_turn_id_if_matches(bridge_dir, turn_id)
            and not _terminal_turn_boundary_matches_idle_bridge(bridge_dir, params, turn_id)
        )
    ):
        _logger.info(
            "Codex forwarder ignored stale terminal error",
            extra=debug_event(
                "codex_terminal_error_ignored",
                session_id=session_id,
                turn_id=turn_id,
                reason="stale_or_ambiguous_turn",
            ),
        )
        return False
    if turn_id is not None:
        forwarder_state.surfaced_terminal_error_turns.add(turn_id)
        if error.is_safety_block:
            forwarder_state.safety_blocked_turns.add(turn_id)
    forwarder_state.turn_failure_surfaced = True
    return True


async def _handle_completed_event(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    params: _JsonObject,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    forwarder_state: _CodexForwarderState | None,
    bridge_dir: Path | None = None,
    file_observer_bridge_dir: Path | None = None,
) -> None:
    """
    Flush pending text and mirror one completed Codex item.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param delta_coalescer: Optional text-delta coalescer to flush
        before the completed item.
    :param forwarder_state: Optional state that records completed
        Plan-mode items.
    :param file_observer_bridge_dir: Runner relay directory shared by native children.
    :returns: None.
    """
    if delta_coalescer is not None:
        await delta_coalescer.flush()
    if forwarder_state is not None:
        forwarder_state.record_completed_plan(params)
    await _handle_completed_item(
        client,
        session_id,
        params,
        forwarder_state=forwarder_state,
        bridge_dir=bridge_dir,
        file_observer_bridge_dir=file_observer_bridge_dir,
    )


async def _handle_terminal_turn_boundary(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
    usage_coalescer: _SessionUsageCoalescer,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    elicitation_tracker: _CodexElicitationTaskTracker,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
    on_status_edge: Callable[[_CodexTurnStatusEdge], None] | None = None,
) -> None:
    """Serialize terminal cleanup behind any unfinished authoritative replay."""
    async with _conversation_item_delivery_scope(session_id):
        await _handle_terminal_turn_boundary_inner(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            method=method,
            params=params,
            usage_coalescer=usage_coalescer,
            delta_coalescer=delta_coalescer,
            elicitation_tracker=elicitation_tracker,
            codex_client=codex_client,
            forwarder_state=forwarder_state,
            on_status_edge=on_status_edge,
        )


async def _handle_terminal_turn_boundary_inner(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
    usage_coalescer: _SessionUsageCoalescer,
    delta_coalescer: _OutputTextDeltaCoalescer | None,
    elicitation_tracker: _CodexElicitationTaskTracker,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
    on_status_edge: Callable[[_CodexTurnStatusEdge], None] | None = None,
) -> None:
    """
    Handle a Codex terminal turn completion/failure boundary.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param method: Codex method, e.g. ``"turn/completed"``.
    :param params: Codex notification params.
    :param usage_coalescer: Coalescer holding latest token usage.
    :param delta_coalescer: Optional text-delta coalescer to flush
        before terminal status and usage.
    :param elicitation_tracker: Background Codex elicitation tracker.
    :param codex_client: Optional app-server client used for
        synthesized Plan-mode implementation prompts and safety-block drops.
    :param forwarder_state: Optional Plan-mode prompt state.
    :param on_status_edge: Optional callback for an observed native status edge.
    :returns: None.
    """
    # Reconcile control state before any network-backed output flush. Transcript
    # and status posts retain their original order below, but a slow consumer
    # can no longer leave a completed Codex turn steerable in bridge state.
    terminal = _prepare_terminal_turn_event(
        bridge_dir,
        method,
        params,
        forwarder_state=forwarder_state,
    )
    prepared_bridge = (
        read_bridge_state(bridge_dir)
        if bridge_dir is not None and terminal.edge is not None
        else None
    )
    preparation_error: Exception | None = None
    try:
        with _turn_status_publication_scope(session_id, terminal.edge, phase="before_status"):
            if delta_coalescer is not None:
                await delta_coalescer.flush()
            # Safety net: if a compaction was reported in progress but Codex never
            # emitted a completion signal we recognize (e.g. a protocol-spelling
            # drift), force the spinner closed at the turn boundary so it can't hang.
            if (
                forwarder_state is not None
                and forwarder_state.compaction_status_posted == "in_progress"
            ):
                await _post_compaction_status(
                    client, session_id, "completed", forwarder_state=forwarder_state
                )
            await _maybe_persist_interrupted_partial_text(
                client,
                session_id=session_id,
                method=method,
                params=params,
                forwarder_state=forwarder_state,
            )
            await _flush_turn_diff(
                client,
                session_id=session_id,
                params=params,
                forwarder_state=forwarder_state,
            )
            if terminal.edge is not None and terminal.edge.turn_id is not None:
                await _finish_turn_reply(
                    client,
                    session_id,
                    params,
                    turn_id=terminal.edge.turn_id,
                    succeeded=(
                        method == "turn/completed"
                        and terminal.edge.status == "idle"
                        and _turn_status_from_params(params) in (None, "completed")
                    ),
                    forwarder_state=forwarder_state,
                )
    except Exception as exc:  # noqa: BLE001 -- re-raised after publishing the native outcome.
        preparation_error = exc
    if preparation_error is not None and bridge_dir is not None:
        if prepared_bridge is None or read_bridge_state(bridge_dir) != prepared_bridge:
            raise preparation_error
    terminal_turn_id = _terminal_turn_id_from_params(params)
    if forwarder_state is not None and terminal_turn_id is not None:
        forwarder_state.forget_user_message_copies(terminal_turn_id)
    handled = terminal.handled
    # A failed output flush must not discard the native turn's known outcome.
    # Keep this post in the current handler, preserving native event order.
    try:
        if terminal.edge is not None:
            if on_status_edge is not None:
                on_status_edge(terminal.edge)
            await _post_turn_status_edge(client, session_id, terminal.edge)
            if forwarder_state is not None and terminal.edge.status == "failed":
                forwarder_state.turn_failure_surfaced = True
                await forwarder_state.forget_posted_terminals()
    except Exception:
        if preparation_error is not None:
            raise preparation_error from preparation_error.__cause__
        raise
    if preparation_error is not None:
        raise preparation_error
    terminal_thread_id = _thread_id_from_params(params)
    if (
        handled
        and bridge_dir is not None
        and codex_client is not None
        and forwarder_state is not None
        and terminal_thread_id is not None
    ):
        await _track_background_terminals(
            client,
            codex_client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            thread_id=terminal_thread_id,
            forwarder_state=forwarder_state,
        )
    if handled:
        await elicitation_tracker.resolve_by_terminal_turn_event(
            client,
            session_id=session_id,
            params=params,
        )
    if handled and codex_client is not None:
        await _maybe_drop_safety_blocked_turn(
            codex_client,
            thread_id=terminal_thread_id,
            turn_id=terminal_turn_id,
            edge=terminal.edge,
            forwarder_state=forwarder_state,
        )
    if (
        handled
        and method == "turn/completed"
        and bridge_dir is not None
        and codex_client is not None
        and forwarder_state is not None
    ):
        await _maybe_handle_plan_implementation_prompt(
            client,
            codex_client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            params=params,
            forwarder_state=forwarder_state,
        )
    if handled:
        await usage_coalescer.flush()
    if bridge_dir is not None and codex_client is not None:
        await _redeliver_interrupted_steers(
            client, session_id, codex_client, bridge_dir=bridge_dir, params=params
        )


async def _redeliver_interrupted_steers(
    client: httpx.AsyncClient,
    session_id: str,
    codex_client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    params: _JsonObject,
) -> None:
    """
    Re-send steers an interrupted turn dropped before Codex read them.

    Codex discards accepted ``turn/steer`` input it has not consumed when its turn
    is interrupted. Each such steer starts the next turn, or joins the one already
    running, with its original client id, so the message is processed rather than
    lost. A steer that may not have been delivered gets a visible notice instead.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param codex_client: Connected Codex app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex terminal turn params.
    :returns: None.
    """
    turn_id = _terminal_turn_id_from_params(params)
    if turn_id is None:
        return
    interrupted = _turn_status_is_interrupted(_turn_status_from_params(params))
    steers = take_steered_inputs(bridge_dir, turn_id, interrupted=interrupted)
    if not steers or not interrupted:
        return
    thread_id = _thread_id_from_params(params)
    steers = [steer for steer in steers if steer.turn_start_params.get("threadId") == thread_id]
    state = read_bridge_state(bridge_dir)
    read_client_ids: set[str] | None = None
    if thread_id is not None and state is not None and state.thread_id == thread_id:
        try:
            async with asyncio.timeout(_STEER_REDELIVERY_TIMEOUT_SECONDS):
                read_client_ids = await read_turn_user_message_client_ids(
                    codex_client, thread_id=thread_id, turn_id=turn_id
                )
        except Exception:  # the interrupted turn's outcome is already published.
            _logger.warning(
                "Codex forwarder could not read interrupted turn %s", turn_id, exc_info=True
            )
    for steer in steers:
        if read_client_ids is not None and steer.client_message_id in read_client_ids:
            continue
        # Without the turn's items a re-send could duplicate a message Codex read.
        if (
            thread_id is None
            or read_client_ids is None
            or not await _redeliver_steer(codex_client, bridge_dir, steer, thread_id=thread_id)
        ):
            await _post_undelivered_steer_notice(client, session_id, steer)


async def _redeliver_steer(
    codex_client: CodexAppServerClient,
    bridge_dir: Path,
    steer: CodexSteeredInput,
    *,
    thread_id: str,
) -> bool:
    """
    Deliver one dropped steer again and record it for the turn that receives it.

    A steer rejected because the bridge's active turn just ended is retried once.

    :param codex_client: Connected Codex app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param steer: The steer to deliver.
    :param thread_id: Thread the steer belongs to, e.g. ``"thread_abc123"``.
    :returns: Whether Codex acknowledged the steer.
    """
    for _attempt in range(2):
        sent_state = read_bridge_state(bridge_dir)
        if sent_state is None or sent_state.thread_id != thread_id:
            return False
        try:
            async with asyncio.timeout(_STEER_REDELIVERY_TIMEOUT_SECONDS):
                acknowledged_turn_id = await _resend_steer(codex_client, steer, sent_state)
        except CodexAppServerResponseError as error:
            if sent_state.active_turn_id is not None and is_stale_active_turn_error(error):
                clear_active_turn_id_if_matches(bridge_dir, sent_state.active_turn_id)
                continue
            _logger.warning("Codex rejected a re-sent steer", exc_info=True)
            return False
        except Exception:  # a lost reply may have delivered it, so it is not sent again.
            _logger.warning("Codex forwarder could not re-send a steer", exc_info=True)
            return False
        if acknowledged_turn_id is None:
            return False
        owner_turn_id = acknowledged_turn_id
        if not record_acknowledged_turn_id(bridge_dir, sent_state, acknowledged_turn_id):
            # A turn/start that raced another turn may return an id that never starts.
            current_state = read_bridge_state(bridge_dir)
            if current_state is not None and current_state.active_turn_id is not None:
                owner_turn_id = current_state.active_turn_id
        # A later turn may be interrupted before reading this input too.
        record_steered_input(bridge_dir, replace(steer, turn_id=owner_turn_id))
        _logger.info("Codex forwarder re-sent a dropped steer: turn_id=%s", owner_turn_id)
        return True
    return False


async def _post_undelivered_steer_notice(
    client: httpx.AsyncClient, session_id: str, steer: CodexSteeredInput
) -> None:
    """
    Tell the user a steer dropped by an interrupted turn may not have reached Codex.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param steer: The steer that was not delivered again.
    :returns: None.
    """
    input_items = steer.turn_start_params.get("input")
    texts = [
        item["text"]
        for item in (input_items if isinstance(input_items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    preview = textwrap.shorten(" ".join(texts), width=80, placeholder="…")
    message = f'Your message "{preview}"' if preview else "A message you sent"
    await _post_assistant_notice(
        client,
        session_id,
        marker=f"steer-undelivered-{steer.client_message_id}",
        text=f"{message} may not have reached Codex after the turn was stopped. "
        "Send it again if it isn't answered.",
    )


async def _resend_steer(
    codex_client: CodexAppServerClient,
    steer: CodexSteeredInput,
    state: CodexNativeBridgeState,
) -> str | None:
    """
    Deliver a dropped steer again, as a new turn or into the turn already running.

    :param codex_client: Connected Codex app-server client.
    :param steer: The steer to deliver.
    :param state: Current bridge state; its active turn receives the steer.
    :returns: The turn id Codex acknowledged, or ``None`` when the response had none.
    """
    if state.active_turn_id is None:
        response = await codex_client.request("turn/start", steer.turn_start_params)
        result = response.get("result")
        turn = result.get("turn") if isinstance(result, dict) else None
        acknowledged_turn_id = turn.get("id") if isinstance(turn, dict) else None
    else:
        response = await codex_client.request(
            "turn/steer",
            {
                "threadId": state.thread_id,
                "expectedTurnId": state.active_turn_id,
                "input": steer.turn_start_params.get("input"),
                "clientUserMessageId": steer.client_message_id,
            },
        )
        result = response.get("result")
        acknowledged_turn_id = result.get("turnId") if isinstance(result, dict) else None
    if isinstance(acknowledged_turn_id, str) and acknowledged_turn_id:
        return acknowledged_turn_id
    return None


async def _maybe_drop_safety_blocked_turn(
    codex_client: CodexAppServerClient,
    *,
    thread_id: str | None,
    turn_id: str | None,
    edge: _CodexTurnStatusEdge | None,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Drop a turn the provider's safety systems refused from Codex's thread history.

    Codex re-sends the whole thread on every turn, so a refused turn left in
    place gets every later request refused too. File changes are kept.

    :param codex_client: Connected Codex app-server client.
    :param thread_id: Codex thread id, e.g. ``"thread_abc123"``.
    :param turn_id: Terminal Codex turn id, e.g. ``"turn_abc123"``.
    :param edge: Status edge derived from the terminal event, if any.
    :param forwarder_state: Optional state recording standalone safety refusals.
    :returns: None.
    """
    if turn_id is None or thread_id is None:
        return
    blocked = edge is not None and edge.error is not None and edge.error.is_safety_block
    if forwarder_state is not None and turn_id in forwarder_state.safety_blocked_turns:
        forwarder_state.safety_blocked_turns.discard(turn_id)
        blocked = True
    if not blocked:
        return
    try:
        async with asyncio.timeout(_CODEX_SAFETY_DROP_TIMEOUT_SECONDS):
            # Both drop methods cut the thread tail, so a newer turn would go too.
            listed = await codex_client.request(
                "thread/turns/list",
                {
                    "threadId": thread_id,
                    "limit": 1,
                    "sortDirection": "desc",
                    "itemsView": "notLoaded",
                },
            )
            result = listed.get("result")
            turns = result.get("data") if isinstance(result, dict) else None
            newest = turns[0] if isinstance(turns, list) and turns else None
            if not isinstance(newest, dict) or newest.get("id") != turn_id:
                _logger.info("Codex forwarder kept safety-blocked turn, a newer turn exists")
                return
            try:
                await codex_client.request(
                    "thread/revert", {"threadId": thread_id, "beforeTurnId": turn_id}
                )
            except CodexAppServerResponseError as exc:
                if not codex_rejects_request_method(exc, "thread/revert"):
                    raise
                # Codex releases before thread/revert can only drop the latest turns.
                await codex_client.request(
                    "thread/rollback", {"threadId": thread_id, "numTurns": 1}
                )
    except Exception:  # the refusal is already surfaced as a failed turn.
        _logger.warning(
            "Codex forwarder could not drop safety-blocked turn: turn_id=%s",
            turn_id,
            exc_info=True,
        )


def _handle_usage_update(
    usage_coalescer: _SessionUsageCoalescer,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState | None = None,
) -> None:
    """
    Record a Codex usage notification without blocking visible output.

    :param usage_coalescer: Coalescer receiving latest token usage.
    :param params: Codex ``thread/tokenUsage/updated`` params.
    :param forwarder_state: Optional forwarder state; its ``model`` is
        attached to the post so the server can price cumulative tokens.
    :returns: None.
    """
    model = forwarder_state.model if forwarder_state is not None else None
    usage_coalescer.record(params, model=model)


async def _handle_turn_plan_updated(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
) -> None:
    """
    Mirror a Codex plan update in the todo panel.

    Codex emits plan changes as app-server notifications rather than
    ordinary assistant text. The forwarder posts the structured plan as an
    ``external_session_todos`` event so the web ``TodoPanel`` renders it like
    Claude's todo list without duplicating it in the chat transcript.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``turn/plan/updated`` params.
    :returns: None.
    """
    todos = _plan_todos_from_update(params)
    if todos is not None:
        await _post_external_session_todos(
            client,
            session_id=session_id,
            todos=todos,
        )


def _handle_turn_diff_updated(
    params: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Record the latest aggregated working-tree diff for the active turn.

    Codex emits ``turn/diff/updated`` repeatedly as a turn's edits land,
    each carrying the full unified diff so far. Posting every update would
    spam the transcript with a growing diff, so the forwarder only stashes
    the newest diff here and flushes it once at the terminal turn boundary
    (:func:`_flush_turn_diff`). A no-op without ``forwarder_state`` (tests
    that bypass ``supervise_forwarder``).

    :param params: Codex ``turn/diff/updated`` params, e.g.
        ``{"threadId": "thread_1", "turnId": "turn_1", "diff": "--- a/x\\n..."}``.
    :param forwarder_state: Optional mutable state holding per-turn diffs.
    :returns: None.
    """
    if forwarder_state is None:
        return
    turn_id = _turn_id_from_payload(params)
    if turn_id is None:
        return
    diff = params.get("diff")
    forwarder_state.note_turn_diff(turn_id, diff if isinstance(diff, str) else "")


async def _handle_mcp_startup_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    params: _JsonObject,
) -> None:
    """
    Mirror one Codex MCP-server startup update.

    Records the update into the bridge dir (the Stop path and turn-error
    text read it) and republishes the full per-server map to Omnigent so the
    web session shows startup progress. In practice codex delivers these
    edges only to the thread-owning connection (see the comment on
    :data:`_CODEX_MCP_STARTUP_STATUS_METHOD`); when they do arrive they
    carry real terminal states and supersede the synthesized round.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``mcpServer/startupStatus/updated`` params, e.g.
        ``{"name": "safe", "status": "failed", "error": "..."}``.
    :returns: None.
    """
    name = params.get("name")
    status = params.get("status")
    if not (
        isinstance(name, str) and name and isinstance(status, str) and status in MCP_STARTUP_STATES
    ):
        _logger.info("Codex forwarder ignored malformed MCP startup update: %r", params)
        return
    error = params.get("error")
    servers = update_mcp_server_startup(
        bridge_dir,
        name,
        status,
        error=error if isinstance(error, str) and error else None,
    )
    await _post_mcp_startup(client, session_id, servers)


def _expected_mcp_servers_from_config(bridge_dir: Path) -> list[str]:
    """
    Read the enabled MCP server names from the session's Codex config.

    The per-session ``config.toml`` (private ``CODEX_HOME``) is what the
    app-server loads, so its ``[mcp_servers.*]`` tables are exactly the
    servers codex boots at thread start — including the injected
    ``omnigent`` relay server. Codex-internal servers that are not
    config-declared (e.g. ``codex_apps``) are not visible here and are
    simply absent from the synthesized round.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Sorted enabled server names, e.g. ``["omnigent", "safe"]``.
        Empty when the config is missing or unparsable.
    """
    import tomllib

    config_path = codex_home_for_bridge_dir(bridge_dir) / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    return sorted(
        name
        for name, table in servers.items()
        if isinstance(name, str)
        and name
        and isinstance(table, dict)
        and table.get("enabled") is not False
    )


def _mcp_startup_settle_timeout_seconds(bridge_dir: Path) -> float:
    """
    Derive the synthesized round's settle window from the session config.

    Codex bounds each server's spawn+handshake by its per-server
    ``startup_timeout_sec`` (default
    :data:`_MCP_STARTUP_DEFAULT_TIMEOUT_SECONDS`), so the round cannot
    outlive the slowest server's budget; a grace period absorbs spawn
    overhead and the cap keeps a misconfigured budget from pinning the
    band for many minutes.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Settle timeout in seconds, e.g. ``135.0`` for a config whose
        slowest server declares ``startup_timeout_sec = 120``.
    """
    import tomllib

    slowest = _MCP_STARTUP_DEFAULT_TIMEOUT_SECONDS
    config_path = codex_home_for_bridge_dir(bridge_dir) / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        config = {}
    servers = config.get("mcp_servers")
    if isinstance(servers, dict):
        for table in servers.values():
            # Same enabled filter as _expected_mcp_servers_from_config:
            # codex never boots a disabled server, so its budget must not
            # stretch the window for a round it is not part of.
            if not isinstance(table, dict) or table.get("enabled") is False:
                continue
            timeout = table.get("startup_timeout_sec")
            if isinstance(timeout, (int, float)) and timeout > slowest:
                slowest = float(timeout)
    return min(slowest + _MCP_STARTUP_SETTLE_GRACE_SECONDS, _MCP_STARTUP_SETTLE_MAX_SECONDS)


def _arm_mcp_settle_timer(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
) -> asyncio.Task[None]:
    """
    Arm the bounded settle window for an in-flight MCP startup round.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :returns: The settle-timer task.
    """
    timeout = _mcp_startup_settle_timeout_seconds(bridge_dir)

    async def settle_after_window() -> None:
        """Settle the synthesized round once the startup window elapses."""
        await _sleep(timeout)
        await _settle_mcp_startup(
            client, session_id=session_id, bridge_dir=bridge_dir, reason="startup window elapsed"
        )

    return asyncio.create_task(settle_after_window(), name="codex-native-mcp-settle")


async def _seed_mcp_startup_round(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
) -> asyncio.Task[None] | None:
    """
    Record the config-declared MCP servers as ``starting`` and post them.

    Seeds once per app-server launch: ``clear_bridge_state`` wipes the
    recorded map before each launch, and an existing map means a
    forwarder reconnect mid-session — reseeding then would flash a false
    "starting" band for servers that finished booting long ago. A
    reconnect that finds the round still pending does re-arm the settle
    window, though: the previous forwarder's timer died with it, and
    without a replacement a missed idle edge would leave the band stuck
    on "starting" for the rest of the session.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :returns: The armed settle-timer task, or ``None`` when the recorded
        round has already settled.
    """
    existing = read_mcp_startup(bridge_dir)
    if existing:
        if not pending_mcp_servers(existing):
            return None
        _logger.info("Codex MCP startup round still pending after reconnect; re-arming settle")
        return _arm_mcp_settle_timer(client, session_id=session_id, bridge_dir=bridge_dir)
    expected = _expected_mcp_servers_from_config(bridge_dir)
    if not expected:
        return None
    servers: dict[str, dict[str, str | None]] = {}
    for name in expected:
        servers = update_mcp_server_startup(bridge_dir, name, MCP_STARTUP_STARTING)
    _logger.info("Codex MCP startup round synthesized: %s", ", ".join(expected))
    await _post_mcp_startup(client, session_id, servers)
    return _arm_mcp_settle_timer(client, session_id=session_id, bridge_dir=bridge_dir)


async def _settle_mcp_startup(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    reason: str,
) -> None:
    """
    Settle the synthesized MCP startup round, if any of it is unresolved.

    Drops still-``starting`` entries from the bridge map (their real
    terminal states are only ever delivered to the thread-owning
    connection) and posts the settled map so the web band clears.
    Locally-recorded terminal states — ``cancelled`` from a Stop — are
    preserved. Idempotent: a fully settled map is left untouched.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param reason: Settle trigger for logs, e.g. ``"thread went idle"``.
    :returns: None.
    """
    servers, changed = settle_pending_mcp_startup(bridge_dir)
    if not changed:
        return
    _logger.info("Codex MCP startup round settled (%s)", reason)
    await _post_mcp_startup(client, session_id, servers)


_MCP_STARTUP_FORWARDER_EXIT_ERROR = "Codex app-server connection ended before MCP startup finished"
# The runner stops the app-server only after the forwarder returns, so this
# best-effort post gets one short attempt instead of the default retries.
_MCP_STARTUP_FORWARDER_EXIT_POST_TIMEOUT_SECONDS = 5.0


async def _fail_mcp_startup_on_forwarder_exit(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
) -> None:
    """
    Fail the still-``starting`` MCP servers when the forwarder stops.

    The settle timer and idle signal both live in this forwarder, and the
    runner stops the app-server once it exits, so nothing else would ever
    resolve the round and the web band would spin until a relaunch.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :returns: None.
    """
    servers, changed = fail_pending_mcp_startup(bridge_dir, _MCP_STARTUP_FORWARDER_EXIT_ERROR)
    if not changed:
        return
    _logger.warning("Codex MCP startup round failed: forwarder stopped mid-startup")
    await _post_mcp_startup(
        client,
        session_id,
        servers,
        max_attempts=1,
        timeout=_MCP_STARTUP_FORWARDER_EXIT_POST_TIMEOUT_SECONDS,
    )


def _is_thread_idle_status_event(method: str, params: _JsonObject) -> bool:
    """
    Return whether an event reports the thread going idle.

    Codex defers turn execution until MCP startup settles, so a thread
    reaching ``idle`` after a turn proves the startup round is over. This
    is one of the few notifications codex broadcasts to non-owning
    connections, making it the natural live settle signal for the
    synthesized round.

    :param method: Codex method value, e.g. ``"thread/status/changed"``.
    :param params: Codex notification params.
    :returns: ``True`` for an idle ``thread/status/changed``.
    """
    if method != _CODEX_THREAD_STATUS_CHANGED_METHOD:
        return False
    status = params.get("status")
    return isinstance(status, dict) and status.get("type") == "idle"


def _is_thread_system_error_event(method: str, params: _JsonObject) -> bool:
    """
    Return whether an event reports the thread in a system-error state.

    Codex reports this for every ``EventMsg::Error``, including errors that do
    not end a turn, so it can arrive while a turn keeps running.

    :param method: Codex method value, e.g. ``"thread/status/changed"``.
    :param params: Codex notification params.
    :returns: ``True`` for a ``systemError`` ``thread/status/changed``.
    """
    if method != _CODEX_THREAD_STATUS_CHANGED_METHOD:
        return False
    status = params.get("status")
    return isinstance(status, dict) and status.get("type") == "systemError"


def _bridge_turn_is_active(bridge_dir: Path) -> bool:
    """
    Return whether the bridge records a turn that has not reached a terminal event.

    :param bridge_dir: Native Codex bridge directory.
    :returns: ``True`` while the bridge holds an active turn id.
    """
    state = read_bridge_state(bridge_dir)
    return state is not None and state.active_turn_id is not None


async def _handle_thread_system_error(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Fail the session for a system error that no turn is reporting.

    While a turn is active, its own terminal event decides the status. A
    failure already posted for the current turn is not repeated.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory, or ``None`` for a child
        thread, whose status is not the session's.
    :param forwarder_state: Mutable forwarder state holding the turn's failure
        bookkeeping.
    :returns: None.
    """
    if bridge_dir is None or forwarder_state is None:
        return
    if forwarder_state.turn_failure_surfaced or _bridge_turn_is_active(bridge_dir):
        return
    forwarder_state.turn_failure_surfaced = True
    await _post_status(client, session_id, "failed", output=_SYSTEM_ERROR_FAILURE_OUTPUT)
    await forwarder_state.forget_posted_terminals()


def _is_model_output_item_event(method: str, params: _JsonObject) -> bool:
    """
    Return whether an event carries a model-produced turn item.

    The mid-turn settle signal for the synthesized MCP startup round:
    codex defers turn execution until the round ends, so an
    assistant-side item proves the round is over while the turn is still
    running — the idle edge only fires after it. The turn's
    ``userMessage`` item is excluded: like the thread-active edge, it
    materializes when a turn is merely ACCEPTED, which happens
    mid-startup.

    :param method: Codex method value, e.g. ``"item/started"``.
    :param params: Codex notification params.
    :returns: ``True`` for an ``item/started`` / ``item/completed``
        carrying a non-``userMessage`` item.
    """
    if method not in {"item/started", "item/completed"}:
        return False
    item = params.get("item")
    if not isinstance(item, dict):
        return False
    item_type = item.get("type")
    return (
        isinstance(item_type, str)
        and item_type != "userMessage"
        and _user_shell_command(item) is None
    )


async def _post_mcp_startup(
    client: httpx.AsyncClient,
    session_id: str,
    servers: dict[str, dict[str, str | None]],
    *,
    max_attempts: int | None = _POST_MAX_ATTEMPTS,
    timeout: float | None = None,
) -> None:
    """
    Post the current per-MCP-server startup map to Omnigent.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param servers: Full startup map, e.g.
        ``{"safe": {"status": "starting", "error": None}}``.
    :param max_attempts: Maximum POST attempts, e.g. ``1``.
    :param timeout: Optional per-request timeout in seconds, e.g. ``5.0``.
    :returns: None.
    """
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_MCP_STARTUP_TYPE,
        data={"servers": servers},
        max_attempts=max_attempts,
        timeout=timeout,
    )
    _log_failed_session_event_post(_EXTERNAL_MCP_STARTUP_TYPE, response)


def _is_codex_elicitation_request(event: CodexMessage) -> bool:
    """
    Return whether an app-server frame asks this client for input.

    :param event: Codex app-server envelope.
    :returns: ``True`` for supported server-to-client request methods
        that include a JSON-RPC id.
    """
    return (
        _is_codex_request_id(event.get("id"))
        and isinstance(event.get("method"), str)
        and event["method"] in _CODEX_ELICITATION_REQUEST_METHODS
    )


async def _handle_codex_elicitation_request(
    client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    session_id: str,
    event: CodexMessage,
) -> None:
    """
    Forward one Codex input request to Omnigent and reply to app-server.

    The Omnigent hook publishes the web elicitation and blocks until the
    user answers or the wait budget expires. Non-empty 2xx responses
    are Codex JSON-RPC ``result`` payloads and are sent back to the
    app-server with the original request id. Empty 2xx responses mean
    Omnigent timed out or saw the upstream disconnect, so the forwarder
    leaves the request unanswered for the native Codex UI path.

    :param client: HTTP client for Omnigent hook posts.
    :param codex_client: Connected Codex app-server client used to
        send JSON-RPC results.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: Codex JSON-RPC request envelope.
    :returns: None.
    """
    request_id = event.get("id")
    # JSON-RPC notifications have no response channel for an elicitation result.
    if not isinstance(request_id, (int, str)):
        return
    result = await _codex_elicitation_hook_result(
        client,
        session_id,
        event=event,
    )
    if result is None:
        return
    await codex_client.respond(request_id, result)


async def _codex_elicitation_hook_result(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    event: CodexMessage,
) -> _JsonObject | None:
    """
    POST a Codex-shaped elicitation request and parse its result body.

    Empty 2xx responses mean Omnigent timed out or saw the upstream
    disconnect, so the caller should leave the native Codex request
    unanswered or drop a synthetic prompt.

    :param client: HTTP client for Omnigent hook posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: Codex JSON-RPC request envelope.
    :returns: Parsed JSON-RPC result, a safe command rejection, or ``None``.
    """
    method = event.get("method")
    request_id = event.get("id")
    response = await _post_codex_elicitation_request(
        client,
        session_id,
        event=event,
    )
    if response is None:
        return None
    if response.status_code >= 400:
        _logger.warning(
            "Codex elicitation hook rejected request: method=%s status=%s body=%s",
            method,
            response.status_code,
            response.text[:512],
        )
        # A malformed optional execpolicy decision must not leave Codex's
        # command request unanswered and strand the active turn.
        if method == _CODEX_COMMAND_EXECUTION_REQUEST_APPROVAL_METHOD:
            return {"decision": "decline"}
        return None
    if not response.content:
        _logger.info(
            "Codex elicitation hook returned empty body; leaving app-server request pending: "
            "method=%s request_id=%r",
            method,
            request_id,
        )
        return None
    try:
        result = response.json()
    except ValueError:
        _logger.warning(
            "Codex elicitation hook returned non-JSON body: method=%s body=%s",
            method,
            response.text[:512],
        )
        return None
    if not isinstance(result, dict):
        _logger.warning(
            "Codex elicitation hook returned non-object result: method=%s result=%r",
            method,
            result,
        )
        return None
    return result


async def _elicitation_retry_sleep(seconds: float) -> None:
    """
    Indirection over :func:`asyncio.sleep` for the elicitation re-POST
    backoff, so tests can stub it without clobbering the process-global
    ``asyncio.sleep``.

    :param seconds: Seconds to sleep, e.g. ``1.0``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


async def _post_codex_elicitation_request(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    event: CodexMessage,
) -> httpx.Response | None:
    """
    POST a Codex server-to-client request to the Omnigent hook endpoint,
    re-POSTing across severed long-polls.

    This is deliberately separate from ``_post_session_event``:
    elicitation hook posts are long-poll request/reply calls, not
    idempotent event writes. Proxies sever long-polls and the server can
    restart mid-wait; a single failed POST used to abandon the prompt to
    the native-TUI path — invisible for a headless sub-agent session.
    Codex elicitation ids are deterministic per (session, method, rpc id),
    so a re-POST of the same envelope re-parks the SAME elicitation
    server-side (keeping the approval card alive) and can collect a
    verdict that landed between attempts via the server's pre-resolved
    tombstone. Retries transport errors and 5xx responses within the
    ``_CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS`` budget. A 429 means a
    rate limiter refused the request before the server took it, so it is
    waited out inside the same budget (``Retry-After`` as a floor, then a
    jittered backoff that grows) and sent again. Other 2xx and 4xx
    responses are final.

    :param client: HTTP client for Omnigent hook posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: Codex JSON-RPC request envelope.
    :returns: The final hook response, or ``None`` when the retry budget
        ran out, a rate limit included — the caller leaves the native
        request unanswered rather than answer for the user.
    """
    url = f"/v1/sessions/{url_component(session_id)}/hooks/codex-elicitation-request"
    timeout = httpx.Timeout(
        _CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS,
        connect=_CODEX_ELICITATION_CONNECT_TIMEOUT_SECONDS,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CODEX_ELICITATION_REQUEST_TIMEOUT_SECONDS
    backoff_s = _CODEX_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS
    while True:
        response: httpx.Response | None = None
        attempt_started = loop.time()
        try:
            response = await wait_out_rate_limits(
                lambda: client.post(url, json=event, timeout=timeout),
                budget_s=max(0.0, deadline - loop.time()),
            )
        except httpx.HTTPError:
            _logger.warning(
                "Codex elicitation hook POST failed; retrying: method=%s",
                event.get("method"),
                exc_info=True,
            )
        held_s = loop.time() - attempt_started
        if response is not None and response.status_code == 429:
            # Still limited when the budget ran out: the request never reached the user,
            # so nobody may be answered for. A decline would reach Codex as "rejected
            # by user".
            _logger.warning(
                "Codex elicitation hook still rate limited after waiting; the request did "
                "not reach the user: method=%s",
                event.get("method"),
            )
            return None
        if response is not None and response.status_code < 500:
            return response
        if response is not None:
            # 5xx = proxy gateway error on a severed long-poll, or a
            # restarting server — the verdict may still be pending.
            _logger.warning(
                "Codex elicitation hook returned %s; retrying: method=%s",
                response.status_code,
                event.get("method"),
            )
        if loop.time() + backoff_s >= deadline:
            _logger.warning(
                "Codex elicitation hook retry budget exhausted: method=%s",
                event.get("method"),
            )
            return None
        await _elicitation_retry_sleep(backoff_s)
        if held_s >= _CODEX_ELICITATION_HELD_POLL_FLOOR_SECONDS:
            # The gateway severed a held poll rather than a sick server refusing
            # it: re-POST inside the server's re-park grace so the approval card
            # survives the gap instead of clearing between polls. Growth is kept
            # for fast failures, which are the ones worth backing off from.
            backoff_s = _CODEX_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS
        else:
            backoff_s = min(backoff_s * 2, _CODEX_ELICITATION_RETRY_MAX_BACKOFF_SECONDS)


def _note_native_plan_implementation_prompt(
    forwarder_state: _CodexForwarderState,
    event: CodexMessage,
) -> None:
    """
    Dedupe against Codex builds that emit the Plan prompt natively.

    The current Codex TUI owns the final Plan-mode picker locally, but
    if a future app-server starts emitting it as ``requestUserInput``,
    the Omnigent bridge should relay that native request and skip its
    synthetic fallback for the same turn.

    :param forwarder_state: Mutable forwarder state.
    :param event: Codex server-to-client request envelope.
    :returns: None.
    """
    if event.get("method") != _CODEX_TOOL_REQUEST_USER_INPUT_METHOD:
        return
    params = event.get("params")
    if not isinstance(params, dict):
        return
    if not _is_plan_implementation_request_user_input(params):
        return
    turn_id = _turn_id_from_payload(params)
    if turn_id is not None:
        forwarder_state.mark_prompted(turn_id)


def _is_plan_implementation_request_user_input(params: _JsonObject) -> bool:
    """
    Return whether ``requestUserInput`` is the Plan implementation picker.

    :param params: Codex ``item/tool/requestUserInput`` params.
    :returns: ``True`` for the final Plan-mode implementation prompt.
    """
    questions = params.get("questions")
    if not isinstance(questions, list):
        return False
    for question in questions:
        if not isinstance(question, dict):
            continue
        if question.get("id") == _PLAN_IMPLEMENTATION_QUESTION_ID:
            return True
        if question.get("question") == _PLAN_IMPLEMENTATION_TITLE:
            return True
    return False


async def _maybe_handle_plan_implementation_prompt(
    client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    session_id: str,
    bridge_dir: Path,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Publish and resolve the Plan-mode implementation prompt in Omnigent Web.

    Codex's terminal UI asks ``Implement this plan?`` after a completed
    Plan-mode turn, but that picker is local to the TUI. The app-server
    does emit the completed ``plan`` item, so the forwarder synthesizes
    the same user-facing question through the existing Codex
    ``requestUserInput`` hook and starts the selected follow-up turn.

    :param client: HTTP client for Omnigent hook posts.
    :param codex_client: Connected Codex app-server client.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``turn/completed`` params.
    :param forwarder_state: Mutable forwarder state.
    :returns: None.
    """
    turn_id = _turn_id_from_payload(params.get("turn")) or _turn_id_from_payload(params)
    if turn_id is None:
        return
    context = forwarder_state.plan_prompt_context(turn_id)
    if context is None:
        return
    thread_id, plan_text = context
    forwarder_state.mark_prompted(turn_id)
    result = await _codex_elicitation_hook_result(
        client,
        session_id,
        event=_plan_implementation_request_event(thread_id, turn_id),
    )
    selected = _selected_plan_implementation_answer(result)
    if selected == _PLAN_IMPLEMENTATION_NO or selected is None:
        return
    if selected == _PLAN_IMPLEMENTATION_YES:
        await _start_plan_implementation_turn(
            codex_client,
            bridge_dir=bridge_dir,
            thread_id=thread_id,
            text=_PLAN_IMPLEMENTATION_CODING_MESSAGE,
            forwarder_state=forwarder_state,
        )
        return
    if selected == _PLAN_IMPLEMENTATION_CLEAR_CONTEXT:
        await _start_clear_context_plan_implementation_turn(
            codex_client,
            bridge_dir=bridge_dir,
            plan_text=plan_text,
            forwarder_state=forwarder_state,
        )


def _plan_implementation_request_event(thread_id: str, turn_id: str) -> CodexMessage:
    """
    Build a Codex ``requestUserInput`` request for the Plan prompt.

    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param turn_id: Codex turn id that produced the plan, e.g.
        ``"turn_123"``.
    :returns: Codex JSON-RPC request envelope.
    """
    return {
        "id": f"plan_implementation:{turn_id}",
        "method": _CODEX_TOOL_REQUEST_USER_INPUT_METHOD,
        "params": {
            "threadId": thread_id,
            "turnId": turn_id,
            "itemId": f"{turn_id}:plan_implementation",
            "questions": [
                {
                    "id": _PLAN_IMPLEMENTATION_QUESTION_ID,
                    "header": "Plan",
                    "question": _PLAN_IMPLEMENTATION_TITLE,
                    "isOther": False,
                    "isSecret": False,
                    "options": [
                        {
                            "label": _PLAN_IMPLEMENTATION_YES,
                            "description": "Switch to Default and start coding.",
                        },
                        {
                            "label": _PLAN_IMPLEMENTATION_CLEAR_CONTEXT,
                            "description": "Fresh thread with this plan.",
                        },
                        {
                            "label": _PLAN_IMPLEMENTATION_NO,
                            "description": "Continue planning with the model.",
                        },
                    ],
                }
            ],
        },
    }


def _selected_plan_implementation_answer(result: _JsonObject | None) -> str | None:
    """
    Extract the selected Plan prompt label from a Codex hook result.

    :param result: Codex ``requestUserInput`` result payload.
    :returns: Selected option label, or ``None`` when absent.
    """
    if result is None:
        return None
    answers = result.get("answers")
    if not isinstance(answers, dict):
        return None
    question_answer = answers.get(_PLAN_IMPLEMENTATION_QUESTION_ID)
    if not isinstance(question_answer, dict):
        return None
    values = question_answer.get("answers")
    if not isinstance(values, list) or not values:
        return None
    selected = values[0]
    return selected if isinstance(selected, str) and selected else None


async def _start_plan_implementation_turn(
    codex_client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    thread_id: str,
    text: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Start a Codex Default-mode implementation turn on an existing thread.

    :param codex_client: Connected Codex app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex thread id, e.g. ``"thread_123"``.
    :param text: User input for the turn.
    :param forwarder_state: Mutable state with the current model.
    :returns: None.
    """
    collaboration_mode = _default_collaboration_mode(forwarder_state)
    if collaboration_mode is None:
        _logger.warning(
            "Codex plan implementation skipped: current model or "
            "developer_instructions state is unknown"
        )
        return
    response = await codex_client.request(
        "turn/start",
        {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text}],
            "collaborationMode": collaboration_mode,
        },
    )
    result = response.get("result")
    turn = result.get("turn") if isinstance(result, dict) else None
    turn_id = turn.get("id") if isinstance(turn, dict) else None
    if isinstance(turn_id, str) and turn_id:
        update_active_turn_id(bridge_dir, turn_id)


async def _start_clear_context_plan_implementation_turn(
    codex_client: CodexAppServerClient,
    *,
    bridge_dir: Path,
    plan_text: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Start a fresh Codex thread and implement the completed plan there.

    :param codex_client: Connected Codex app-server client.
    :param bridge_dir: Native Codex bridge directory.
    :param plan_text: Completed plan markdown from the prior thread.
    :param forwarder_state: Mutable state with the current model.
    :returns: None.
    """
    # Gate before creating the new thread — a gate failure after switch leaves an orphaned thread.
    if _default_collaboration_mode(forwarder_state) is None:
        _logger.warning(
            "Codex clear-context plan implementation skipped: current model or "
            "developer_instructions state is unknown"
        )
        return
    thread_response = await codex_client.request(
        "thread/start",
        {"model": forwarder_state.model, "sessionStartSource": "clear"},
    )
    result = thread_response.get("result")
    thread = result.get("thread") if isinstance(result, dict) else None
    thread_id = thread.get("id") if isinstance(thread, dict) else None
    if not isinstance(thread_id, str) or not thread_id:
        _logger.warning("Codex clear-context plan implementation skipped: new thread id missing")
        return
    forwarder_state.forwarder_started_thread_id = thread_id
    update_thread_id(bridge_dir, thread_id)
    text = f"{_PLAN_IMPLEMENTATION_CLEAR_CONTEXT_PREFIX}\n\n{plan_text}"
    await _start_plan_implementation_turn(
        codex_client,
        bridge_dir=bridge_dir,
        thread_id=thread_id,
        text=text,
        forwarder_state=forwarder_state,
    )


def _default_collaboration_mode(
    forwarder_state: _CodexForwarderState,
) -> _JsonObject | None:
    """
    Build Codex's Default collaboration mode for ``turn/start``.

    :returns: Codex ``CollaborationMode`` JSON object, or ``None`` when the
        model or developer-instructions state is not yet confirmed.
    """
    if not forwarder_state.model:
        return None
    if not forwarder_state.developer_instructions_known:
        return None
    return {
        "mode": "default",
        "settings": {
            "model": forwarder_state.model,
            "reasoning_effort": None,
            "developer_instructions": forwarder_state.developer_instructions,
        },
    }


@dataclass(frozen=True)
class _CodexAsyncQuestion:
    """
    One question from a Codex ``request_user_input_async`` call.

    The Codex TUI answers each question of a call on its own, so each gets
    its own card.

    :param item_id: Codex ``agentMessage`` item id, e.g. ``"call_abc"``.
    :param index: Position of the question in the call, e.g. ``0``. Codex
        identifies an answer by item id and index.
    :param title: Question text, e.g. ``"Pick one"``.
    :param options: Option labels, e.g. ``("Alpha", "Beta")``.
    :param thread_id: Asking Codex thread id, e.g. ``"thread_abc"``.
    :param turn_id: Asking Codex turn id, e.g. ``"turn_abc"``, or ``None``.
    """

    item_id: str
    index: int
    title: str
    options: tuple[str, ...]
    thread_id: str
    turn_id: str | None

    @property
    def key(self) -> str:
        """
        Identify the question within the session.

        :returns: Key, e.g. ``"call_abc:0"``.
        """
        return _async_question_key(self.item_id, self.index)

    @property
    def request_id(self) -> str:
        """
        Synthetic ``requestUserInput`` request id for the question card.

        :returns: Request id, e.g. ``"async_question:call_abc:0"``.
        """
        return f"{_CODEX_ASYNC_QUESTION_REQUEST_PREFIX}{self.key}"


def _async_question_key(item_id: str, index: int) -> str:
    """
    Build the key of one async question.

    :param item_id: Codex ``agentMessage`` item id, e.g. ``"call_abc"``.
    :param index: Position of the question in the call, e.g. ``0``.
    :returns: Key, e.g. ``"call_abc:0"``.
    """
    return f"{item_id}:{index}"


def _codex_async_questions(params: _JsonObject) -> list[_CodexAsyncQuestion]:
    """
    Parse the questions of a Codex async question from ``item/completed`` params.

    :param params: Codex ``item/completed`` params whose ``agentMessage``
        item carries ``delivery: "async"`` and ``questions``, e.g.
        ``[{"title": "Pick one", "options": ["Alpha", "Beta"]}]``.
    :returns: Parsed questions in asking order; empty for any other item.
    """
    item = params.get("item")
    if not isinstance(item, dict) or item.get("type") != "agentMessage":
        return []
    item_id = item.get("id")
    thread_id = params.get("threadId")
    turn_id = params.get("turnId")
    raw_questions = item.get("questions")
    if item.get("delivery") != "async" or not isinstance(raw_questions, list):
        return []
    if not isinstance(item_id, str) or not item_id:
        return []
    if not isinstance(thread_id, str) or not thread_id:
        return []
    questions: list[_CodexAsyncQuestion] = []
    for index, raw_question in enumerate(raw_questions):
        if not isinstance(raw_question, dict):
            continue
        title = raw_question.get("title")
        options = raw_question.get("options")
        if not isinstance(title, str) or not title:
            continue
        labels = tuple(
            option
            for option in (options if isinstance(options, list) else [])
            if isinstance(option, str) and option
        )
        questions.append(
            _CodexAsyncQuestion(
                item_id=item_id,
                index=index,
                title=title,
                options=labels,
                thread_id=thread_id,
                turn_id=turn_id if isinstance(turn_id, str) and turn_id else None,
            )
        )
    return questions


def _async_question_request_event(question: _CodexAsyncQuestion) -> CodexMessage:
    """
    Build the ``requestUserInput`` request that shows an async question card.

    :param question: Parsed Codex async question.
    :returns: Codex JSON-RPC request envelope.
    """
    # Like the Codex TUI picker: the options, then a free-text "Other" row.
    params: _JsonObject = {
        "threadId": question.thread_id,
        "turnId": question.turn_id,
        "itemId": question.item_id,
        "isBlocking": False,
        "questions": [
            {
                "id": str(question.index),
                "question": question.title,
                "isOther": True,
                "isSecret": False,
                "options": [{"label": label} for label in question.options],
            }
        ],
    }
    return {
        "id": question.request_id,
        "method": _CODEX_TOOL_REQUEST_USER_INPUT_METHOD,
        "params": params,
    }


def _async_question_reply_text(
    question: _CodexAsyncQuestion,
    result: _JsonObject | None,
) -> str | None:
    """
    Format Omnigent answers as the Codex TUI's async question reply message.

    :param question: Parsed Codex async question.
    :param result: Codex ``requestUserInput`` result, e.g.
        ``{"answers": {"0": {"answers": ["Alpha"]}}}``.
    :returns: Tagged user message text with one entry, as the TUI sends for
        each answered question, or ``None`` when nothing was answered.
    """
    answers = result.get("answers") if result is not None else None
    answer = answers.get(str(question.index)) if isinstance(answers, dict) else None
    values = answer.get("answers") if isinstance(answer, dict) else None
    texts = [
        value
        for value in (values if isinstance(values, list) else [])
        if isinstance(value, str) and value
    ]
    if not texts:
        return None
    question_item_id = [_CODEX_ASYNC_QUESTION_TOOL, question.item_id, question.index]
    entry = {
        "answer": ", ".join(texts),
        "question": question.title,
        "questionItemId": json.dumps(question_item_id, separators=(",", ":")),
    }
    body = json.dumps([entry], ensure_ascii=False, separators=(",", ":"))
    tag = _CODEX_ASYNC_QUESTION_REPLY_TAG
    return f"<{tag}>\n{body}\n</{tag}>"


def _async_question_replies(
    text: str, question_keys: Collection[str]
) -> Iterator[tuple[int, int, list[_JsonObject]]]:
    """
    Find the tagged replies to known async questions in a Codex user message.

    A tagged block counts only when every entry names one of
    ``question_keys`` and some entry has answer text, so a quoted,
    partial, empty or malformed example stays ordinary text.

    :param text: Codex ``userMessage`` text.
    :param question_keys: Keys of the async questions Codex asked,
        e.g. ``{"call_abc:0"}``.
    :returns: Iterator of ``(start, end, entries)`` for each reply, where
        ``text[start:end]`` spans its tags.
    """
    decoder = json.JSONDecoder()
    position = 0
    while opening := _CODEX_ASYNC_QUESTION_REPLY_OPEN_PATTERN.search(text, position):
        position = opening.end()
        # Decode before finding the closing tag, which an answer string may contain.
        try:
            entries, end = decoder.raw_decode(text, position)
        except ValueError:
            continue
        closing = _CODEX_ASYNC_QUESTION_REPLY_CLOSE_PATTERN.match(text, end)
        if closing is None or not isinstance(entries, list):
            continue
        position = closing.end()
        keys = [_async_question_reply_entry_key(entry) for entry in entries]
        if (
            keys
            and all(key is not None and key in question_keys for key in keys)
            and _async_question_reply_answers(entries)
        ):
            yield opening.start(), closing.end(), entries


def _async_question_reply_answers(entries: list[_JsonObject]) -> list[str]:
    """
    Return the answer texts of a tagged async question reply.

    :param entries: Decoded reply entries, each naming an asked question.
    :returns: Nonempty ``answer`` strings, e.g. ``["Alpha"]``.
    """
    answers = [entry.get("answer") for entry in entries]
    return [answer for answer in answers if isinstance(answer, str) and answer]


def _async_question_reply_entry_key(entry: object) -> str | None:
    """
    Return the key of the async question one reply entry answers.

    :param entry: Decoded reply entry whose ``questionItemId`` is a JSON
        string, e.g. ``'["request_user_input_async","call_abc",0]'``.
    :returns: The question key, e.g. ``"call_abc:0"``, or ``None`` when the
        entry does not name an async question.
    """
    question_item_id = entry.get("questionItemId") if isinstance(entry, dict) else None
    try:
        parts = json.loads(question_item_id) if isinstance(question_item_id, str) else None
    except ValueError:
        return None
    if (
        isinstance(parts, list)
        and len(parts) == 3
        and parts[0] == _CODEX_ASYNC_QUESTION_TOOL
        and isinstance(parts[1], str)
        and parts[1]
        and type(parts[2]) is int
    ):
        return _async_question_key(parts[1], parts[2])
    return None


def _async_question_reply_keys(text: str, question_keys: Collection[str]) -> list[str]:
    """
    Return the keys of the async questions a Codex user message answers.

    Only a message that is wholly one tagged reply answers questions, as the
    TUI picker and the cards send it; a reply quoted inside other text is an
    ordinary message.

    :param text: Codex ``userMessage`` text.
    :param question_keys: Keys of the async questions Codex asked.
    :returns: Answered question keys, e.g. ``["call_abc:0"]``, or ``[]``.
    """
    replies = list(_async_question_replies(text, question_keys))
    if len(replies) != 1:
        return []
    start, end, entries = replies[0]
    if text[:start].strip() or text[end:].strip():
        return []
    keys: list[str] = []
    for entry in entries:
        key = _async_question_reply_entry_key(entry)
        if key is not None and key not in keys:
            keys.append(key)
    return keys


async def _send_async_question_reply(
    client: httpx.AsyncClient,
    session_id: str,
    question: _CodexAsyncQuestion,
    reply: str,
) -> None:
    """
    Send an async question answer as an ordinary user message on the session.

    The server delivers it like composer input, steering the running turn or
    starting one, as the Codex TUI does with its own reply.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param question: Answered Codex async question.
    :param reply: Tagged reply from :func:`_async_question_reply_text`.
    :returns: None.
    """
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": reply}]},
            },
        )
        response.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "Codex async question answer could not be sent: question=%s",
            question.key,
            exc_info=True,
        )
        await _post_assistant_notice(
            client,
            session_id,
            marker=f"async-question-undelivered-{question.item_id}-{question.index}",
            text=f'Couldn\'t send your answer to "{question.title}" to Codex. '
            "Answer it again in the terminal.",
        )


async def _handle_turn_started(
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path | None,
    params: _JsonObject,
    *,
    on_status_edge: Callable[[_CodexTurnStatusEdge], None] | None = None,
) -> bool:
    """
    Forward a Codex terminal turn start event.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``turn/started`` params.
    :param on_status_edge: Optional callback for the observed running edge.
    :returns: ``True`` when the running edge was published and accepted.
    """
    edge = _turn_started_status_edge(bridge_dir, params)
    if on_status_edge is not None:
        on_status_edge(edge)
    return await _post_turn_status_edge(client, session_id, edge)


async def _post_missed_turn_start(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    thread_id: str,
    event: CodexMessage,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Publish ``running`` for the active turn when its ``turn/started`` was missed.

    A fresh thread's subscription lands after its first turn started, so the
    turn's first live item (normally its ``userMessage``) is the earliest sign
    this connection gets that Codex began it. Resume replay is excluded: it
    publishes its own verdict from the resumed turn's status.
    """
    params = event.get("params")
    if (
        event.get("method") not in {"item/started", "item/completed"}
        or not isinstance(params, dict)
        or params.get("threadId") != thread_id
    ):
        return
    turn_id = _turn_id_from_payload(params)
    if turn_id is None or turn_id == forwarder_state.running_reported_turn_id:
        return
    # Resume replay may end this turn concurrently; its terminal edge must win.
    async with _conversation_item_delivery_scope(session_id):
        # Resume replay may have published this turn's running while this item waited.
        if turn_id == forwarder_state.running_reported_turn_id:
            return
        state = read_bridge_state(bridge_dir)
        if (
            state is None
            or state.active_turn_id != turn_id
            or params.get("threadId") != state.thread_id
        ):
            return
        # A failure already posted for the turn, such as a stopped goal's, stays its status.
        if _turn_failure_already_posted(forwarder_state, turn_id):
            forwarder_state.running_reported_turn_id = turn_id
            return
        # Only an accepted publish settles this turn's running; a failed one is retried by
        # the next live item, rather than suppressing recovery for the rest of the turn.
        published = await _post_turn_status_edge(
            client,
            session_id,
            _CodexTurnStatusEdge(status="running", turn_id=turn_id, source="item:recovered"),
        )
        if published:
            forwarder_state.running_reported_turn_id = turn_id


def _turn_started_status_edge(
    bridge_dir: Path | None,
    params: _JsonObject,
) -> _CodexTurnStatusEdge:
    """
    Record a Codex turn start and return the Omnigent running edge.

    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``turn/started`` params.
    :returns: Running status edge for the observed turn start.
    """
    turn = params.get("turn")
    turn_id = _turn_id_from_payload(turn) or _turn_id_from_payload(params)
    if bridge_dir is not None:
        update_active_turn_id(bridge_dir, turn_id)
    return _CodexTurnStatusEdge(
        status="running",
        turn_id=turn_id,
        source="turn/started",
    )


def _prepare_terminal_turn_event(
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
    *,
    forwarder_state: _CodexForwarderState | None = None,
) -> _PreparedTerminalTurn:
    """
    Reconcile a terminal Codex turn and retain its later status post.

    :param bridge_dir: Native Codex bridge directory.
    :param method: Codex method, e.g. ``"turn/completed"``.
    :param params: Codex turn event params.
    :param forwarder_state: Optional connection state used to suppress a
        terminal boundary whose standalone error was already surfaced.
    :returns: Whether the event was handled and its optional status edge.
    """
    terminal_turn_id = _terminal_turn_id_from_params(params)
    if (
        forwarder_state is not None
        and forwarder_state.goal_failure_awaits_turn
        and terminal_turn_id is not None
    ):
        # A goal-limit failure that named no turn belongs to this boundary.
        forwarder_state.goal_failure_awaits_turn = False
        forwarder_state.surfaced_terminal_error_turns.add(terminal_turn_id)
    if (
        forwarder_state is not None
        and terminal_turn_id is not None
        and terminal_turn_id in forwarder_state.surfaced_terminal_error_turns
    ):
        if bridge_dir is not None:
            clear_active_turn_id_if_matches(bridge_dir, terminal_turn_id)
        _logger.info(
            "Codex forwarder suppressed terminal boundary after surfaced failure: "
            "method=%s turn_id=%s",
            method,
            terminal_turn_id,
        )
        return _PreparedTerminalTurn(handled=True, edge=None)
    edge = _terminal_turn_status_edge(bridge_dir, method, params)
    if edge is None:
        _logger.info(
            "Codex forwarder ignored stale terminal turn event: method=%s turn_id=%s",
            method,
            terminal_turn_id,
        )
        return _PreparedTerminalTurn(handled=False, edge=None)
    return _PreparedTerminalTurn(handled=True, edge=edge)


def _terminal_turn_status_edge(
    bridge_dir: Path | None,
    method: str,
    params: _JsonObject,
) -> _CodexTurnStatusEdge | None:
    """
    Return the terminal Omnigent edge for a Codex terminal turn event.

    The edge is produced when the event clears the recorded active turn, or
    when it safely recovers a missed ``turn/started`` for the bridge's current
    thread. Stale or ambiguous terminal events return ``None``.

    :param bridge_dir: Native Codex bridge directory.
    :param method: Codex terminal method, e.g. ``"turn/completed"``.
    :param params: Codex turn event params.
    :returns: Terminal status edge, or ``None`` when the event is stale.
    """
    terminal_turn_id = _terminal_turn_id_from_params(params)
    # Child threads share the app-server but have no on-disk bridge of their own.
    if bridge_dir is not None and not clear_active_turn_id_if_matches(
        bridge_dir, terminal_turn_id
    ):
        if not _terminal_turn_boundary_matches_idle_bridge(bridge_dir, params, terminal_turn_id):
            return None
        source = f"{method}:recovered"
    else:
        source = method
    # A failed turn carries ``turn.error`` (or an ``error`` item) even when
    # Codex reports it via ``turn/completed`` ("silent success"). Force
    # ``failed`` and attach the error so the reason is surfaced downstream.
    error = _terminal_error_from_turn(params)
    if error is not None:
        _logger.info(
            "Codex forwarder forcing failed status from turn.error: turn_id=%s method=%s kind=%s",
            terminal_turn_id,
            method,
            error.kind,
        )
        return _CodexTurnStatusEdge(
            status="failed",
            turn_id=terminal_turn_id,
            source=f"{source}:turn-error",
            error=error,
        )
    if _turn_status_is_failed(params):
        _logger.info(
            "Codex forwarder forcing failed status from turn.status: turn_id=%s method=%s",
            terminal_turn_id,
            method,
        )
        return _CodexTurnStatusEdge(
            status="failed",
            turn_id=terminal_turn_id,
            source=f"{source}:turn-failed",
        )
    if method == "turn/completed":
        if _turn_items_are_empty(params):
            _logger.warning(
                "Codex forwarder observed an empty turn (zero items): "
                "turn_id=%s method=%s; mapping to idle",
                terminal_turn_id,
                method,
            )
        if bridge_dir is not None and _turn_status_from_params(params) in (None, "completed"):
            # The model answered, so a certificate failure recorded at launch
            # no longer describes this app-server's egress.
            clear_certificate_failure(bridge_dir)
    return _CodexTurnStatusEdge(
        status="idle" if method == "turn/completed" else "failed",
        turn_id=terminal_turn_id,
        source=source,
    )


def _turn_status_is_failed(params: _JsonObject) -> bool:
    """
    Report whether a Codex turn recorded a ``failed`` status.

    Catches a failure that lacks a populated ``turn.error`` object, so a
    ``turn/completed`` whose ``turn.status`` is ``failed`` still maps to
    ``failed`` rather than ``idle``.

    :param params: Codex turn event params.
    :returns: ``True`` when ``params['turn']['status']`` resolves to ``failed``.
    """
    return _turn_status_from_params(params) in {"failed", "errored"}


def _turn_items_are_empty(params: _JsonObject) -> bool:
    """
    Report whether a Codex turn explicitly carried zero items.

    Only an explicitly present but empty ``items`` list counts as "empty":
    a missing ``items`` key (e.g. a legacy ``turnId``-only terminal
    notification) is unknown, not empty, and must not trip the WARN.

    :param params: Codex turn event params.
    :returns: ``True`` when ``params['turn']['items']`` is a zero-length list.
    """
    turn = params.get("turn")
    if not isinstance(turn, dict):
        return False
    items = turn.get("items")
    return isinstance(items, list) and len(items) == 0


def _terminal_turn_id_from_params(params: _JsonObject) -> str | None:
    """
    Extract the terminal turn id from Codex turn-boundary params.

    :param params: Codex ``turn/completed`` / ``turn/failed`` params.
    :returns: Codex turn id, e.g. ``"turn_abc123"``, or ``None``.
    """
    turn = params.get("turn")
    return _turn_id_from_payload(turn) or _turn_id_from_payload(params)


def _terminal_turn_boundary_matches_idle_bridge(
    bridge_dir: Path,
    params: _JsonObject,
    terminal_turn_id: str | None,
) -> bool:
    """
    Return whether a terminal boundary can close a missed-start turn.

    A Codex listener can miss ``turn/started`` while reconnecting. If no
    active turn is recorded, but a later ``turn/completed`` / ``turn/failed``
    event carries the current thread id, the forwarder may safely publish the
    terminal status edge. If another active turn is recorded, the event is
    stale or ambiguous and must stay ignored.

    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex terminal turn event params.
    :param terminal_turn_id: Terminal turn id from the event, e.g.
        ``"turn_abc123"``.
    :returns: ``True`` when the event belongs to the bridge's current idle
        thread and can publish the terminal status edge.
    """
    if terminal_turn_id is None:
        return False
    state = read_bridge_state(bridge_dir)
    if state is None or state.active_turn_id is not None:
        return False
    return _thread_id_from_params(params) == state.thread_id


def _claim_completed_item(
    params: _JsonObject,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> str | None:
    """
    Claim one completed Codex transcript item for Omnigent posting.

    Returns the stable source id when the caller should post the item; ``None``
    when it was already posted this connection (dedup gate). Also advances the
    anonymous-item counter on a successful claim so the next anonymous
    item in the same (thread, turn) gets a fresh key.

    When ``forwarder_state`` is ``None``, dedup is disabled and the function
    derives a source id directly (used in tests that bypass ``supervise_forwarder``).

    :param params: Codex ``item/completed`` params.
    :param item: Codex item payload.
    :param forwarder_state: Optional mutable state holding synced-item
        keys and anonymous-item counters.
    :returns: Stable source id when the item should be posted to AP, otherwise ``None``.
    """
    if forwarder_state is None:
        return _source_id(params, item)
    item_key, is_anon = _completed_item_key(params, item, forwarder_state)
    if not forwarder_state.claim_item_key(item_key):
        return None
    thread_id = _thread_id_from_params(params) or "thread"
    turn_id = params.get("turnId")
    turn_id = turn_id if isinstance(turn_id, str) and turn_id else "turn"
    if is_anon:
        forwarder_state.advance_anon_counter(thread_id, turn_id)
    elif item.get("type") == "userMessage" and isinstance(item.get("content"), list):
        content = json.dumps(item["content"], sort_keys=True)
        content_digest = hashlib.sha256(content.encode()).hexdigest()
        resumed = _CODEX_RESUME_POSITION_ITEM_ID.fullmatch(str(item.get("id"))) is not None
        if forwarder_state.pair_user_message_copy(
            (thread_id, turn_id, content_digest), resumed=resumed
        ):
            _logger.info("Codex forwarder skipped duplicate user message: key=%s", item_key)
            return None
    return item_key


async def _handle_completed_item(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    *,
    forwarder_state: _CodexForwarderState | None = None,
    bridge_dir: Path | None = None,
    file_observer_bridge_dir: Path | None = None,
) -> None:
    """Serialize and forward one completed Codex transcript item."""
    async with _conversation_item_delivery_scope(session_id):
        await _handle_completed_item_inner(
            client,
            session_id,
            params,
            forwarder_state=forwarder_state,
            bridge_dir=bridge_dir,
            file_observer_bridge_dir=file_observer_bridge_dir,
        )


async def _handle_completed_item_inner(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    *,
    forwarder_state: _CodexForwarderState | None = None,
    bridge_dir: Path | None = None,
    file_observer_bridge_dir: Path | None = None,
) -> None:
    """
    Forward one Codex completed item event when it maps to Omnigent history.

    Deduplicates via ``_claim_completed_item`` so replay and live deliveries
    of the same item only write once. Collab items are dispatched separately.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param forwarder_state: Optional mutable state for dedup tracking.
    :returns: None.
    """
    item = params.get("item")
    if not isinstance(item, dict):
        return
    item_type = item.get("type")
    turn_id = _turn_id_from_payload(params)
    if item_type in {"agentMessage", "plan"} and forwarder_state is not None and turn_id:
        item_id = item.get("id")
        forwarder_state.discard_partial_text_item(
            turn_id=turn_id,
            item_type=item_type,
            item_id=item_id if isinstance(item_id, str) and item_id else None,
        )
    _logger.info(
        "Codex forwarder observed completed item: turn_id=%s item_type=%s",
        turn_id,
        item_type,
    )
    # Child-spawn items register sessions; they do not append transcript records
    # and must not go through the dedup gate.
    # Completed spawns may run on child routes so nested children attach to the
    # root parent, matching ``collabAgentToolCall`` behavior.
    if item_type == _CODEX_COLLAB_AGENT_ITEM_TYPE:
        if forwarder_state is not None:
            await _handle_collab_item(client, params, item, forwarder_state)
        return
    if item_type == _CODEX_SUBAGENT_ACTIVITY_ITEM_TYPE:
        if forwarder_state is not None:
            await _handle_subagent_activity(client, params, item, forwarder_state)
        return
    # A context-compaction item is a status edge, not transcript history:
    # clear the compaction spinner. Handled before the dedup gate (it never
    # appends an item).
    if item_type == _CODEX_COMPACTION_ITEM_TYPE:
        await _post_compaction_status(
            client, session_id, "completed", forwarder_state=forwarder_state
        )
        if forwarder_state is None or not forwarder_state.compaction_item_persisted:
            try:
                await _persist_codex_compaction_item(
                    client, session_id=session_id, bridge_dir=bridge_dir
                )
            except Exception as exc:
                _logger.warning(
                    "Failed to persist codex compaction item for %s: %s",
                    session_id,
                    _compaction_persist_failure_reason(exc),
                    exc_info=True,
                )
            else:
                if forwarder_state is not None:
                    forwarder_state.compaction_item_persisted = True
        return
    source_id = _claim_completed_item(params, item, forwarder_state)
    if source_id is None:
        return
    if item_type == "userMessage":
        posted = await _post_user_message(client, session_id, params, item, source_id=source_id)
        if posted and forwarder_state is not None:
            turn_id = _turn_id_from_payload(params)
            if turn_id:
                forwarder_state.note_user_message_posted(turn_id)
        return
    if item_type == "agentMessage":
        # User-before-assistant ordering guarantee. On a fresh thread the
        # forwarder subscribes via ``thread/resume`` only after the first
        # turn starts, so the early ``userMessage`` event can stream past
        # before the subscription lands — it is then recovered only via a
        # later resume backfill, which can post it AFTER this reply. Since
        # Omnigent assigns each mirrored item a position by POST arrival order
        # and the web UI renders strictly by position, that inverts the
        # bubbles. Recover and post the turn's user message first so it
        # always takes the earlier position.
        await _ensure_user_message_posted(client, session_id, params, forwarder_state)
        posted = await _post_agent_message(client, session_id, params, item, source_id=source_id)
        if (
            posted
            and forwarder_state is not None
            and turn_id
            and item.get("phase") != "commentary"
        ):
            forwarder_state.turns_awaiting_reply.discard(turn_id)
        return
    if item_type == "plan":
        posted = await _post_plan_item(client, session_id, params, item, source_id=source_id)
        if posted and forwarder_state is not None and turn_id:
            forwarder_state.turns_awaiting_reply.discard(turn_id)
        return
    if _user_shell_command(item) is not None:
        await _post_user_shell_item(
            client,
            session_id,
            params,
            item,
            forwarder_state=forwarder_state,
            source_id=source_id,
        )
        return
    if item_type in _REVIEW_MODE_ITEM_TYPES:
        await _post_review_mode_marker(client, session_id, params, item, source_id=source_id)
        return
    if item_type in _TOOL_ITEM_TYPES:
        if item_type == "fileChange":
            if forwarder_state is not None and isinstance(file_change_id := item.get("id"), str):
                forwarder_state.pending_file_changes.pop(file_change_id, None)
            await _observe_file_change(
                file_observer_bridge_dir if file_observer_bridge_dir is not None else bridge_dir,
                item,
            )
        await _post_tool_item(
            client,
            session_id,
            params,
            item,
            forwarder_state=forwarder_state,
            source_id=source_id,
        )


async def _maybe_persist_interrupted_partial_text(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    method: str,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Mirror an interrupted Codex turn and persist any buffered visible text.

    Normal Codex turns emit durable ``item/completed`` records, so their
    streamed deltas remain transient. Interrupted turns can end with only
    streamed deltas and a terminal ``turn/completed`` status of
    ``interrupted``. In that case, publish ``session.interrupted`` and
    persist the visible partial answer as a real assistant message before
    the session goes idle.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param method: Codex terminal method, e.g. ``"turn/completed"``.
    :param params: Codex terminal notification params.
    :param forwarder_state: Mutable forwarder state carrying partial text.
    :returns: None.
    """
    if method != "turn/completed":
        return
    if not _turn_status_is_interrupted(_turn_status_from_params(params)):
        return
    turn_id = _terminal_turn_id_from_params(params)
    response_id = _response_id(_params_with_turn_id(params, turn_id)) if turn_id else None
    await _post_session_interrupted(client, session_id, response_id=response_id)
    if forwarder_state is None:
        return
    if turn_id is None:
        return
    buffers = forwarder_state.consume_partial_text_for_turn(turn_id)
    buffers_to_persist = [
        buffer
        for buffer in buffers
        if _claim_partial_text_buffer(params, turn_id, buffer, forwarder_state)
    ]
    text = "".join(buffer.text() for buffer in buffers_to_persist)
    if not text:
        return
    scoped_params = _params_with_turn_id(params, turn_id)
    await _ensure_user_message_posted(client, session_id, scoped_params, forwarder_state)
    await _post_interrupted_partial_agent_message(client, session_id, scoped_params, text)


def _claim_partial_text_buffer(
    params: _JsonObject,
    turn_id: str,
    buffer: _PartialTextBuffer,
    forwarder_state: _CodexForwarderState,
) -> bool:
    """
    Claim the completed-item dedup key for a persisted partial text buffer.

    :param params: Codex terminal notification params.
    :param turn_id: Codex turn id, e.g. ``"turn_123"``.
    :param buffer: Partial text buffer being persisted.
    :param forwarder_state: Mutable forwarder state with item dedup keys.
    :returns: ``True`` when the partial buffer should be persisted.
    """
    if buffer.item_id is None:
        return True
    thread_id = _thread_id_from_params(params) or "thread"
    return forwarder_state.claim_item_key(f"{thread_id}:{turn_id}:{buffer.item_id}")


async def _post_interrupted_partial_agent_message(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    text: str,
) -> None:
    """
    Persist an interrupted Codex turn's visible partial assistant text.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex turn params including ``turnId``.
    :param text: Partial assistant text, e.g. ``"The answer is"``.
    :returns: None.
    """
    thread_id = _thread_id_from_params(params) or "thread"
    turn_id = _turn_id_from_payload(params) or "turn"
    await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": _AGENT_NAME,
            "interrupted": True,
            "content": [{"type": "output_text", "text": text}],
        },
        response_id=_response_id(params),
        source_id=f"{thread_id}:{turn_id}:interrupted-partial",
    )


async def _flush_turn_diff(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Post the turn's aggregated working-tree diff as a single tool card.

    Codex streams ``turn/diff/updated`` during a turn; the forwarder keeps
    only the newest diff (:meth:`_CodexForwarderState.note_turn_diff`) and
    flushes it once here, at the terminal turn boundary, so the transcript
    is not spammed with a growing diff on every edit. The aggregated diff is
    mirrored as a ``turn_diff`` ``function_call`` / ``function_call_output``
    pair — the same rail as the per-edit ``apply_patch`` cards — so it reads
    as a distinct end-of-turn summary and also captures edits made outside
    ``fileChange`` items (e.g. via shell ``sed``/redirects). Live-only:
    resume backfill replays ``item/completed`` records, not this
    notification, so a resumed session relies on the per-edit ``fileChange``
    cards instead. Idempotent — the stored diff is consumed on flush, so a
    second terminal boundary for the same turn is a no-op.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex terminal turn-boundary params.
    :param forwarder_state: Mutable forwarder state holding the stored diff.
    :returns: None.
    """
    if forwarder_state is None:
        return
    turn_id = _terminal_turn_id_from_params(params)
    if turn_id is None:
        return
    diff = forwarder_state.consume_turn_diff(turn_id)
    if not diff:
        return
    response_id = _response_id(_params_with_turn_id(params, turn_id))
    call_id = f"{_TURN_DIFF_CALL_ID_PREFIX}{turn_id}"
    thread_id = _thread_id_from_params(params) or "thread"
    source_id = f"{thread_id}:{turn_id}:turn-diff"
    async with _conversation_item_delivery_scope(session_id):
        await _post_external_item(
            client,
            session_id,
            item_type="function_call",
            item_data={
                "agent": _AGENT_NAME,
                "name": "turn_diff",
                "arguments": "{}",
                "call_id": call_id,
            },
            response_id=response_id,
            source_id=f"{source_id}:call",
        )
        await _post_external_item(
            client,
            session_id,
            item_type="function_call_output",
            item_data={"call_id": call_id, "output": diff},
            response_id=response_id,
            source_id=f"{source_id}:output",
        )


async def _handle_collab_item(
    client: httpx.AsyncClient,
    params: _JsonObject,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Handle a Codex ``collabAgentToolCall`` completed item.

    Registers newly discovered child threads and posts Omnigent status updates
    from the collab-agent state snapshot in the item. Does not write
    durable transcript records — the transcript for each child arrives
    via that child's own ``item/completed`` stream.

    :param client: HTTP client for Omnigent event posts.
    :param params: Codex ``item/completed`` params.
    :param item: Codex ``collabAgentToolCall`` item.
    :param forwarder_state: Mutable state for child-thread mappings.
    :returns: None.
    """
    if item.get("tool") != _CODEX_COLLAB_SPAWN_TOOL:
        return
    parent_session_id = _parent_session_id_from_forwarder_state(forwarder_state)
    if parent_session_id is None:
        return
    parent_thread_id = _collab_parent_thread_id(params, item)
    for child_thread_id in _collab_receiver_thread_ids(item):
        forwarder_state.note_child_model(child_thread_id, item.get("model"), source="requested")
        await _ensure_child_session(
            client,
            parent_session_id=parent_session_id,
            parent_thread_id=parent_thread_id,
            child_thread_id=child_thread_id,
            item=item,
            forwarder_state=forwarder_state,
        )
    await _post_collab_agent_statuses(client, item=item, forwarder_state=forwarder_state)


async def _handle_subagent_activity(
    client: httpx.AsyncClient,
    params: _JsonObject,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """Register a child announced by Codex's native activity item."""
    if item.get("kind") != "started":
        return
    child_thread_id = item.get("agentThreadId")
    if not isinstance(child_thread_id, str) or not child_thread_id:
        return
    parent_session_id = _parent_session_id_from_forwarder_state(forwarder_state)
    if parent_session_id is None:
        return
    await _ensure_child_session(
        client,
        parent_session_id=parent_session_id,
        parent_thread_id=_thread_id_from_params(params),
        child_thread_id=child_thread_id,
        item=item,
        forwarder_state=forwarder_state,
    )


def _parent_session_id_from_forwarder_state(
    forwarder_state: _CodexForwarderState,
) -> str | None:
    """
    Return the parent Omnigent session id stored on the forwarder state.

    Set by ``supervise_forwarder`` when the loop starts. Returns ``None``
    when called from a context that did not set a parent session (e.g.
    direct handler tests that bypass ``supervise_forwarder``).

    :param forwarder_state: Mutable forwarder state.
    :returns: Parent session id, e.g. ``"conv_parent"``, or ``None``.
    """
    return forwarder_state.parent_session_id


async def _ensure_child_session(
    client: httpx.AsyncClient,
    *,
    parent_session_id: str,
    parent_thread_id: str | None,
    child_thread_id: str,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Ensure a Codex child thread has an Omnigent child session row.

    Registers the child via ``_register_child_session`` when unknown,
    then backfills its history at most once per connection.

    :param client: HTTP client for Omnigent event posts.
    :param parent_session_id: Parent Omnigent session id, e.g. ``"conv_parent"``.
    :param parent_thread_id: Parent Codex thread id, or ``None``.
    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param item: Codex child-spawn item.
    :param forwarder_state: Mutable state for child-thread mappings.
    :returns: None.
    """
    child_session_id = forwarder_state.session_for_child_thread(child_thread_id)
    if child_session_id is None:
        child_session_id = await _register_child_session(
            client,
            parent_session_id=parent_session_id,
            parent_thread_id=parent_thread_id,
            child_thread_id=child_thread_id,
            item=item,
        )
        if child_session_id is None:
            return
        forwarder_state.note_child_thread(child_thread_id, child_session_id)
    # Backfill is done via the codex_client stored on the state.
    codex_client = forwarder_state.codex_client
    if codex_client is not None and forwarder_state.needs_child_thread_backfill(child_thread_id):
        await _backfill_child_thread(
            client,
            codex_client,
            parent_session_id=parent_session_id,
            child_session_id=child_session_id,
            child_thread_id=child_thread_id,
            forwarder_state=forwarder_state,
        )
    _queue_child_model_sync(client, forwarder_state, child_thread_id)


def _queue_child_model_sync(
    client: httpx.AsyncClient,
    forwarder_state: _CodexForwarderState,
    child_thread_id: str,
) -> None:
    """
    Queue a report of a registered Codex child's own model on its session.

    The report rides the child's ordered lane, like the child's other posts.

    :param client: HTTP client for Omnigent event posts.
    :param forwarder_state: Connection state holding child mappings and models.
    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :returns: None. Skips a child without a session or a known model.
    """
    child_session_id = forwarder_state.session_for_child_thread(child_thread_id)
    if child_session_id is None or child_thread_id not in forwarder_state.child_models:
        return
    stream = forwarder_state.child_stream(client, child_thread_id, child_session_id)
    queued = _QueuedChildEvent(
        deliver=functools.partial(
            _sync_model_change, client, session_id=child_session_id, forwarder_state=stream.state
        ),
        enqueued_at=asyncio.get_running_loop().time(),
    )
    stream.enqueue(queued, forwarder_state.child_delivery_slots)


async def _register_child_session(
    client: httpx.AsyncClient,
    *,
    parent_session_id: str,
    parent_thread_id: str | None,
    child_thread_id: str,
    item: _JsonObject,
) -> str | None:
    """
    POST ``external_codex_subagent_start`` and return the child session id.

    :param client: HTTP client for Omnigent event posts.
    :param parent_session_id: Parent Omnigent session id, e.g. ``"conv_parent"``.
    :param parent_thread_id: Parent Codex thread id, or ``None``.
    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param item: Codex child-spawn item.
    :returns: Omnigent child session id, or ``None`` on failure.
    """
    data: _JsonObject = {"thread_id": child_thread_id}
    if parent_thread_id is not None:
        data["parent_thread_id"] = parent_thread_id
    tool_call_id = item.get("id")
    if isinstance(tool_call_id, str) and tool_call_id:
        data["tool_call_id"] = tool_call_id
    # Display name for the child. Without it the server stamps its fixed
    # fallback and the title keeps the raw thread id, which surfaces as a UUID
    # in the sub-agent rail and the composer tray.
    nickname = item.get("agent_nickname")
    if isinstance(nickname, str) and nickname:
        data["agent_nickname"] = nickname
    if isinstance(item.get("parent_item_id"), str):
        data["parent_item_id"] = item["parent_item_id"]
    response = await _post_session_event(
        client,
        parent_session_id,
        event_type=_EXTERNAL_CODEX_SUBAGENT_START_TYPE,
        data=data,
    )
    if response is None or response.status_code >= 400:
        _log_failed_session_event_post(_EXTERNAL_CODEX_SUBAGENT_START_TYPE, response)
        return None
    return _extract_child_session_id(response, child_thread_id)


def _extract_child_session_id(
    response: httpx.Response,
    child_thread_id: str,
) -> str | None:
    """
    Extract the child session id from an ``external_codex_subagent_start`` response.

    :param response: Omnigent HTTP response.
    :param child_thread_id: Codex child thread id for error logging.
    :returns: Omnigent child session id, or ``None`` when absent or malformed.
    """
    child_session_id = response.json().get("child_session_id")
    if not isinstance(child_session_id, str) or not child_session_id:
        _logger.warning(
            "Codex sub-agent registration missing child_session_id: thread_id=%s",
            child_thread_id,
        )
        return None
    return child_session_id


async def _reattach_descendant_thread(
    client: httpx.AsyncClient,
    params: _JsonObject,
    *,
    expected_thread_id: str | None,
    codex_client: CodexAppServerClient | None,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Register a sub-agent of this thread whose spawn this connection never saw.

    Child routing lives in memory, so after a runner relaunch every sub-agent
    spawned earlier is unknown, and when the parent sends one of them new work
    no spawn item names it again. Codex records each thread's spawn parent, so
    an unregistered thread descending from this forwarder's thread is
    registered; the server returns the existing child session for a known
    thread id.

    :param client: HTTP client for Omnigent event posts.
    :param params: Codex notification params from the unregistered thread.
    :param expected_thread_id: This forwarder's Codex thread id, e.g.
        ``"thread_parent"``.
    :param codex_client: Connected Codex app-server client, or ``None`` to use
        the one on ``forwarder_state``.
    :param forwarder_state: Mutable state holding the child-thread mappings.
    :returns: None. The thread is mapped to a child session when it descends
        from ``expected_thread_id``.
    """
    if forwarder_state is None or expected_thread_id is None:
        return
    codex_client = codex_client or forwarder_state.codex_client
    parent_session_id = forwarder_state.parent_session_id
    thread_id = _thread_id_from_params(params)
    if (
        codex_client is None
        or parent_session_id is None
        or thread_id is None
        or thread_id == expected_thread_id
        or forwarder_state.session_for_child_thread(thread_id) is not None
        or thread_id in forwarder_state.lineage_checked_threads
    ):
        return
    forwarder_state.lineage_checked_threads.add(thread_id)
    thread = await _read_codex_thread(codex_client, thread_id)
    if thread is None or not await _thread_descends_from(
        codex_client, thread, expected_thread_id, forwarder_state
    ):
        return
    response = await _post_session_event(
        client,
        parent_session_id,
        event_type=_EXTERNAL_CODEX_SUBAGENT_START_TYPE,
        data=_codex_child_name_data(thread_id, thread),
    )
    child_session_id = (
        _extract_child_session_id(response, thread_id)
        if response is not None and response.status_code < 400
        else None
    )
    if child_session_id is None:
        _log_failed_session_event_post(_EXTERNAL_CODEX_SUBAGENT_START_TYPE, response)
        # Its next event retries, rather than dropping the sub-agent for the connection.
        forwarder_state.lineage_checked_threads.discard(thread_id)
        return
    # A thread announced on this connection is a fresh spawn whose own
    # registration still replays its history; an earlier forwarder already
    # mirrored any other thread's, and replaying it inline would stall the parent.
    announced = thread_id in forwarder_state.pending_child_threads
    forwarder_state.note_child_thread(thread_id, child_session_id)
    if thread.get("ephemeral") is True and thread.get("forkedFromId") == expected_thread_id:
        # An ephemeral fork of this parent's thread is a side chat whose
        # registration this connection missed (e.g. after a relaunch).
        forwarder_state.note_side_chat_thread(thread_id)
    forwarder_state.note_child_model(thread_id, thread.get("model"), source="snapshot")
    _queue_child_model_sync(client, forwarder_state, thread_id)
    if not announced:
        forwarder_state.note_child_thread_subscribed(thread_id)
    _logger.warning(
        "Codex forwarder re-attached sub-agent thread %s to child session %s",
        thread_id,
        child_session_id,
        extra=debug_event(
            "codex_subagent_reattached",
            session_id=parent_session_id,
            child_session_id=child_session_id,
            thread_id=thread_id,
            announced=announced,
        ),
    )


async def _read_codex_thread(
    codex_client: CodexAppServerClient, thread_id: str
) -> _JsonObject | None:
    """
    Read one Codex thread's metadata without its turns.

    :param codex_client: Connected Codex app-server client.
    :param thread_id: Codex thread id, e.g. ``"thread_child"``.
    :returns: The ``Thread`` object, or ``None`` when Codex cannot read it.
    """
    try:
        async with asyncio.timeout(_CODEX_THREAD_LINEAGE_READ_TIMEOUT_SECONDS):
            response = await codex_client.request(
                "thread/read", {"threadId": thread_id, "includeTurns": False}
            )
    except (RuntimeError, OSError, TimeoutError) as exc:
        _logger.info(
            "Codex forwarder could not read thread %s: %s: %s", thread_id, type(exc).__name__, exc
        )
        return None
    result = response.get("result")
    thread = result.get("thread") if isinstance(result, dict) else None
    return thread if isinstance(thread, dict) else None


async def _thread_descends_from(
    codex_client: CodexAppServerClient,
    thread: _JsonObject,
    ancestor_thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> bool:
    """
    Whether a Codex thread was spawned, directly or through sub-agents, by another.

    :param codex_client: Connected Codex app-server client, used to read
        intermediate spawn parents.
    :param thread: Codex ``Thread`` object to classify.
    :param ancestor_thread_id: Thread the spawn chain must reach, e.g.
        ``"thread_parent"``.
    :param forwarder_state: State whose registered children count as
        descendants of ``ancestor_thread_id``.
    :returns: ``True`` when the spawn chain reaches ``ancestor_thread_id`` or
        a registered child within :data:`_CODEX_THREAD_LINEAGE_MAX_DEPTH` hops.
    """
    current: _JsonObject | None = thread
    for _ in range(_CODEX_THREAD_LINEAGE_MAX_DEPTH):
        spawn_parent = _codex_thread_spawn_parent(current) if current is not None else None
        if spawn_parent is None:
            return False
        if (
            spawn_parent == ancestor_thread_id
            or forwarder_state.session_for_child_thread(spawn_parent) is not None
        ):
            return True
        current = await _read_codex_thread(codex_client, spawn_parent)
    return False


def _codex_thread_spawn_parent(thread: _JsonObject) -> str | None:
    """
    Return the thread that spawned a Codex sub-agent thread.

    :param thread: Codex ``Thread`` object, e.g. from ``thread/read``.
    :returns: Spawning thread id from the ``source.subAgent.thread_spawn``
        metadata, or ``None`` for a thread that is not a spawned sub-agent.
    """
    source = _thread_spawn_source(thread)
    parent_thread_id = source.get("parent_thread_id") if source is not None else None
    return parent_thread_id if isinstance(parent_thread_id, str) and parent_thread_id else None


async def _backfill_child_thread(
    client: httpx.AsyncClient,
    codex_client: CodexAppServerClient,
    *,
    parent_session_id: str,
    child_session_id: str,
    child_thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Replay a child thread's backlog and upsert its name metadata.

    Called at most once per connection per child (guarded by
    ``subscribed_child_threads``). Fetches the child's rollout via
    ``thread/resume`` (or its ``thread/read`` fallback), upserts the
    nickname/role labels, and replays any already-completed items. Live
    items arriving after discovery flow through the normal routing path;
    the dedup key prevents overlap.

    :param client: HTTP client for Omnigent event posts.
    :param codex_client: Connected Codex app-server client.
    :param parent_session_id: Parent Omnigent session id, e.g.
        ``"conv_parent"``.
    :param child_session_id: Omnigent child session id, e.g.
        ``"conv_child"``.
    :param child_thread_id: Codex child thread id, e.g.
        ``"thread_child"``.
    :param forwarder_state: Mutable state for sub-agent mappings.
    :returns: None.
    """
    response = await _resume_child_thread_or_log(
        codex_client, child_thread_id=child_thread_id, forwarder_state=forwarder_state
    )
    if response is None:
        return
    await _apply_child_resume(
        client,
        parent_session_id=parent_session_id,
        child_session_id=child_session_id,
        child_thread_id=child_thread_id,
        response=response,
        forwarder_state=forwarder_state,
    )


def _is_unloaded_subagent_resume_error(exc: Exception) -> bool:
    """
    Return whether ``thread/resume`` was refused for an unloaded v2 sub-agent.

    Multi-agent v2 requires the parent to load a sub-agent thread before it
    can be resumed directly; Codex's own hint is to fall back to
    ``thread/read``.

    :param exc: Exception raised by ``thread/resume``.
    :returns: ``True`` for this specific refusal.
    """
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == -32600
        and _UNLOADED_SUBAGENT_FRAGMENT in (exc.message or "")
    )


async def _resume_child_thread_or_log(
    codex_client: CodexAppServerClient,
    *,
    child_thread_id: str,
    forwarder_state: _CodexForwarderState,
) -> CodexMessage | None:
    """
    Fetch a child thread's backlog, falling back and logging on error.

    Falls back to ``thread/read`` (with ``includeTurns``) when Codex
    refuses ``thread/resume`` for an unloaded multi-agent v2 sub-agent —
    the read returns the same ``{"thread": Thread}`` shape ``thread/resume``
    does, so callers can treat it identically. Any other failure (besides
    the retryable not-ready class) is logged and marked so backfill is not
    retried on a later child item; the child's liveness still comes from its
    own turn/agent-status events, not this history mirror.

    :param codex_client: Connected Codex app-server client.
    :param child_thread_id: Codex child thread id, e.g.
        ``"thread_child"``.
    :param forwarder_state: Mutable state; marks a non-retryable failure
        as done so it is not retried.
    :returns: JSON-RPC response envelope on success, or ``None`` on error.
    """
    try:
        return await codex_client.request("thread/resume", {"threadId": child_thread_id})
    except RuntimeError as exc:
        if _is_thread_not_ready_error(exc):
            _logger.info("Codex child thread %s not ready yet; skipping backfill", child_thread_id)
            return None
        if _is_unloaded_subagent_resume_error(exc):
            try:
                return await codex_client.request(
                    "thread/read", {"threadId": child_thread_id, "includeTurns": True}
                )
            except RuntimeError as read_exc:
                _logger.warning(
                    "Codex forwarder failed to backfill child thread %s via thread/read "
                    "fallback: %s: %s",
                    child_thread_id,
                    type(read_exc).__name__,
                    read_exc,
                )
                forwarder_state.note_child_thread_subscribed(child_thread_id)
                return None
        _logger.warning(
            "Codex forwarder failed to backfill child thread %s: %s: %s",
            child_thread_id,
            type(exc).__name__,
            exc,
        )
        forwarder_state.note_child_thread_subscribed(child_thread_id)
        return None


async def _apply_child_resume(
    client: httpx.AsyncClient,
    *,
    parent_session_id: str,
    child_session_id: str,
    child_thread_id: str,
    response: CodexMessage,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Upsert child name labels and replay its backlogged transcript.

    :param client: HTTP client for Omnigent event posts.
    :param parent_session_id: Parent Omnigent session id, e.g. ``"conv_parent"``.
    :param child_session_id: Omnigent child session id, e.g. ``"conv_child"``.
    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param response: Validated ``thread/resume`` response envelope.
    :param forwarder_state: Mutable state for sub-agent mappings.
    :returns: None.
    """
    # A child lifecycle edge outranks the resume snapshot, including one
    # received while the resume request was awaiting its response.
    resumed_status = _latest_resume_turn_status(response)
    if resumed_status is not None:
        forwarder_state.seed_child_turn_status(child_thread_id, resumed_status)
    await _upsert_child_name_from_resume(
        client,
        parent_session_id=parent_session_id,
        child_thread_id=child_thread_id,
        response=response,
    )
    result = response.get("result")
    if isinstance(result, dict):
        thread = result.get("thread")
        thread_model = thread.get("model") if isinstance(thread, dict) else None
        forwarder_state.note_child_model(
            child_thread_id, thread_model or result.get("model"), source="snapshot"
        )
    # Seed the child's model so replayed child token usage is priced into the
    # child's total_cost_usd — see _SessionUsageCoalescer.
    usage_coalescer = _SessionUsageCoalescer(
        client,
        child_session_id,
        model=forwarder_state.child_model(child_thread_id),
    )
    # A fresh tracker is used for child replay rather than the parent's,
    # because child items do not trigger elicitation requests on the parent.
    child_elicitation_tracker = _CodexElicitationTaskTracker()
    try:
        await _replay_resume_response(
            client,
            session_id=child_session_id,
            bridge_dir=Path(),
            response=response,
            usage_coalescer=usage_coalescer,
            elicitation_tracker=child_elicitation_tracker,
            forwarder_state=forwarder_state,
        )
    finally:
        await child_elicitation_tracker.close()
    forwarder_state.note_child_thread_subscribed(child_thread_id)


def _codex_child_name_data(
    child_thread_id: str,
    thread: _JsonObject,
) -> _JsonObject:
    """
    Build the name-metadata payload for a Codex child upsert.

    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param thread: Codex thread object from a ``thread/resume`` response.
    :returns: Data dict with at least ``thread_id``; name fields added when
        present on the thread object.
    """
    data: _JsonObject = {"thread_id": child_thread_id}
    agent_nickname = thread.get("agentNickname")
    if isinstance(agent_nickname, str) and agent_nickname:
        data["agent_nickname"] = agent_nickname
    agent_role = thread.get("agentRole")
    if isinstance(agent_role, str) and agent_role:
        data["agent_role"] = agent_role
    source = _thread_spawn_source(thread)
    if source is not None:
        parent_thread_id = source.get("parent_thread_id")
        if isinstance(parent_thread_id, str) and parent_thread_id:
            data["parent_thread_id"] = parent_thread_id
        prompt = thread.get("preview") or source.get("prompt")
        if isinstance(prompt, str) and prompt:
            data["prompt"] = prompt
    return data


async def _upsert_child_name_from_resume(
    client: httpx.AsyncClient,
    *,
    parent_session_id: str,
    child_thread_id: str,
    response: CodexMessage,
) -> None:
    """
    Upsert ``agent_nickname`` / ``agent_role`` from a child resume response.

    Idempotent — the server merges labels. No-ops when the resume carries
    no name fields beyond the thread id.

    :param client: HTTP client for Omnigent event posts.
    :param parent_session_id: Parent Omnigent session id, e.g. ``"conv_parent"``.
    :param child_thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param response: Codex ``thread/resume`` response envelope.
    :returns: None.
    """
    result = response.get("result")
    if not isinstance(result, dict):
        return
    thread = result.get("thread")
    if not isinstance(thread, dict):
        return
    data = _codex_child_name_data(child_thread_id, thread)
    if len(data) <= 1:
        return
    response_obj = await _post_session_event(
        client, parent_session_id, event_type=_EXTERNAL_CODEX_SUBAGENT_START_TYPE, data=data
    )
    _log_failed_session_event_post(_EXTERNAL_CODEX_SUBAGENT_START_TYPE, response_obj)


def _thread_spawn_source(thread: _JsonObject) -> _JsonObject | None:
    """
    Return the ``thread_spawn`` source metadata from a Codex thread object.

    :param thread: Codex thread object from a ``thread/started`` or
        ``thread/resume`` payload.
    :returns: The ``thread_spawn`` dict when present, otherwise ``None``.
    """
    source = thread.get("source")
    if not isinstance(source, dict):
        return None
    subagent = source.get("subAgent")
    if not isinstance(subagent, dict):
        return None
    thread_spawn = subagent.get("thread_spawn")
    return thread_spawn if isinstance(thread_spawn, dict) else None


async def _post_collab_agent_statuses(
    client: httpx.AsyncClient,
    *,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> None:
    """
    Publish Omnigent status updates from a Codex collab-agent state snapshot.

    :param client: HTTP client for Omnigent event posts.
    :param item: Codex ``collabAgentToolCall`` item carrying
        ``agentsStates``.
    :param forwarder_state: Mutable state for child-thread mappings.
    :returns: None.
    """
    states = item.get("agentsStates")
    if not isinstance(states, dict):
        return
    for thread_id, state in states.items():
        if not isinstance(thread_id, str) or not isinstance(state, dict):
            continue
        child_session_id = forwarder_state.session_for_child_thread(thread_id)
        if child_session_id is None:
            continue
        ap_status = _omnigent_status_from_collab_state(state)
        if ap_status is None:
            continue
        queued = _QueuedChildEvent(
            deliver=functools.partial(
                _post_collab_agent_status,
                client,
                child_session_id=child_session_id,
                thread_id=thread_id,
                ap_status=ap_status,
                forwarder_state=forwarder_state,
            ),
            enqueued_at=asyncio.get_running_loop().time(),
        )
        forwarder_state.child_stream(client, thread_id, child_session_id).enqueue(
            queued, forwarder_state.child_delivery_slots
        )


async def _post_collab_agent_status(
    client: httpx.AsyncClient,
    *,
    child_session_id: str,
    thread_id: str,
    ap_status: str,
    forwarder_state: _CodexForwarderState,
) -> None:
    """Recheck a queued snapshot while holding the child's publication lock."""
    async with _conversation_item_delivery_scope(child_session_id):
        own_status = forwarder_state.child_turn_status(thread_id)
        if own_status is not None and ap_status != own_status:
            _logger.info(
                "Codex forwarder ignored collab snapshot %s for child with own status %s: "
                "thread_id=%s",
                ap_status,
                own_status,
                thread_id,
            )
            return
        await _post_status(client, child_session_id, ap_status)


def _omnigent_status_from_collab_state(state: _JsonObject) -> str | None:
    """
    Convert a Codex collab-agent state dict to an Omnigent session status.

    :param state: Codex ``CollabAgentState`` dict, e.g.
        ``{"status": "running"}``.
    :returns: Omnigent status literal, e.g. ``"running"``, or ``None`` when
        the Codex status is unrecognized.
    """
    status = state.get("status")
    if status in _CODEX_COLLAB_RUNNING_STATUSES:
        return "running"
    if status in _CODEX_COLLAB_FAILED_STATUSES:
        return "failed"
    if status in {"completed", "interrupted", "shutdown"}:
        return "idle"
    return None


def _collab_receiver_thread_ids(item: _JsonObject) -> list[str]:
    """
    Extract receiver thread ids from a Codex collab-agent item.

    :param item: Codex ``collabAgentToolCall`` item.
    :returns: Deduplicated receiver thread ids in original order.
    """
    raw = item.get("receiverThreadIds")
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for value in raw:
        if isinstance(value, str) and value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


def _collab_parent_thread_id(
    params: _JsonObject,
    item: _JsonObject,
) -> str | None:
    """
    Return the Codex parent thread id for a collab-agent spawn.

    :param params: Codex notification params.
    :param item: Codex ``collabAgentToolCall`` item.
    :returns: Parent thread id, or ``None`` when not determinable.
    """
    sender = item.get("senderThreadId")
    if isinstance(sender, str) and sender:
        return sender
    return _thread_id_from_params(params)


async def _handle_agent_message_delta(
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path | None,
    params: _JsonObject,
    delta_coalescer: _OutputTextDeltaCoalescer,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Forward one live Codex assistant text delta to AP.

    Codex app-server emits ``item/agentMessage/delta`` while a turn is
    running. Omnigent normally persists only the completed ``agentMessage`` item,
    so this path publishes a transient text-delta SSE event and relies on
    the later ``item/completed`` notification for durable completed-turn
    history. The same text is also buffered in memory so an interrupted turn
    that never emits a completed item can still persist the visible partial
    answer.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``item/agentMessage/delta`` params, e.g.
        ``{"turnId": "turn_123", "itemId": "item_123",
        "delta": "hi"}``.
    :param delta_coalescer: Coalescer for high-frequency assistant text
        deltas.
    :param forwarder_state: Optional forwarder state used to recover the
        turn's user message before streaming a recovered assistant delta.
    :returns: None.
    """
    turn_id = _turn_id_from_payload(params)
    delta = params.get("delta")
    if not isinstance(delta, str):
        _logger.warning("Codex agentMessage delta missing string delta: turn_id=%s", turn_id)
        return
    if bridge_dir is not None and not _is_active_turn_delta(bridge_dir, turn_id):
        edge = _delta_recovery_status_edge(bridge_dir, params, turn_id)
        if edge is not None:
            await _ensure_user_message_posted(client, session_id, params, forwarder_state)
            # A failure already posted for the turn, such as a stopped goal's, stays its status.
            if not _turn_failure_already_posted(forwarder_state, turn_id):
                published = await _post_turn_status_edge(client, session_id, edge)
                if published and forwarder_state is not None:
                    forwarder_state.running_reported_turn_id = turn_id
            elif forwarder_state is not None:
                forwarder_state.running_reported_turn_id = turn_id
            _record_partial_text_delta(
                forwarder_state,
                turn_id=turn_id,
                item_type="agentMessage",
                item_id=_item_id_from_delta_params(params),
                delta=delta,
            )
            await delta_coalescer.append(
                delta,
                message_id=_streaming_message_id(params, "agentMessage"),
            )
            return
        _logger.info("Codex forwarder ignored stale assistant delta: turn_id=%s", turn_id)
        return
    _record_partial_text_delta(
        forwarder_state,
        turn_id=turn_id,
        item_type="agentMessage",
        item_id=_item_id_from_delta_params(params),
        delta=delta,
    )
    await delta_coalescer.append(
        delta,
        message_id=_streaming_message_id(params, "agentMessage"),
    )


async def _handle_plan_delta(
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path | None,
    params: _JsonObject,
    delta_coalescer: _OutputTextDeltaCoalescer,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Forward one live Codex plan text delta to AP.

    Plan mode streams visible plan prose through
    ``item/plan/delta`` rather than ``item/agentMessage/delta``.
    Omnigent uses the same transient output-text delta channel for both,
    and the later completed ``plan`` item or structured plan update
    provides the durable completed-turn transcript state. Interrupted turns
    consume the buffered deltas so the visible partial plan is still durable.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex ``item/plan/delta`` params, e.g.
        ``{"turnId": "turn_123", "itemId": "item_plan",
        "delta": "1. Inspect"}``.
    :param delta_coalescer: Coalescer for high-frequency assistant text
        deltas.
    :param forwarder_state: Optional forwarder state used to recover the
        turn's user message before streaming a recovered plan delta.
    :returns: None.
    """
    turn_id = _turn_id_from_payload(params)
    delta = params.get("delta")
    if not isinstance(delta, str):
        _logger.warning("Codex plan delta missing string delta: turn_id=%s", turn_id)
        return
    if bridge_dir is not None and not _is_active_turn_delta(bridge_dir, turn_id):
        edge = _delta_recovery_status_edge(bridge_dir, params, turn_id)
        if edge is not None:
            await _ensure_user_message_posted(client, session_id, params, forwarder_state)
            # A failure already posted for the turn, such as a stopped goal's, stays its status.
            if not _turn_failure_already_posted(forwarder_state, turn_id):
                published = await _post_turn_status_edge(client, session_id, edge)
                if published and forwarder_state is not None:
                    forwarder_state.running_reported_turn_id = turn_id
            elif forwarder_state is not None:
                forwarder_state.running_reported_turn_id = turn_id
            _record_partial_text_delta(
                forwarder_state,
                turn_id=turn_id,
                item_type="plan",
                item_id=_item_id_from_delta_params(params),
                delta=delta,
            )
            await delta_coalescer.append(
                delta,
                message_id=_streaming_message_id(params, "plan"),
            )
            return
        _logger.info("Codex forwarder ignored stale plan delta: turn_id=%s", turn_id)
        return
    _record_partial_text_delta(
        forwarder_state,
        turn_id=turn_id,
        item_type="plan",
        item_id=_item_id_from_delta_params(params),
        delta=delta,
    )
    await delta_coalescer.append(
        delta,
        message_id=_streaming_message_id(params, "plan"),
    )


async def _ensure_user_message_posted(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Guarantee a turn's user message is posted before its assistant reply.

    The forwarder's live stream normally delivers ``userMessage`` before
    ``agentMessage`` for a turn, so this is a no-op. But on a fresh thread
    the subscription can miss the early ``userMessage`` event; this
    recovers it via a targeted ``thread/resume`` and posts it through the
    normal claim/post path so it takes an earlier Omnigent position than the
    reply. The recovered item carries Codex's resume id (e.g. ``item-1``),
    matching the id the resume backfill would later use — so the dedup
    gate drops the backfill's duplicate.

    No-op when ``forwarder_state`` is absent (tests bypassing
    ``supervise_forwarder``), when no Codex client is wired, or when the
    turn's user message was already posted this connection.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params for the assistant
        message whose turn's user message must already be posted.
    :param forwarder_state: Mutable forwarder state tracking posted user
        turns and holding the Codex app-server client.
    :returns: None.
    """
    if forwarder_state is None:
        return
    turn_id = _turn_id_from_payload(params)
    if not turn_id or forwarder_state.has_posted_user_message(turn_id):
        return
    codex_client = forwarder_state.codex_client
    thread_id = _thread_id_from_params(params)
    if codex_client is None or thread_id is None:
        return
    try:
        response = await asyncio.wait_for(
            codex_client.request("thread/resume", {"threadId": thread_id}),
            timeout=_USER_MESSAGE_RECOVERY_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except Exception:  # degrade to current behavior on resume failure.
        _logger.warning(
            "Codex forwarder could not resume to recover user message: thread=%s turn=%s",
            thread_id,
            turn_id,
            exc_info=True,
        )
        return
    user_item = _find_turn_user_message(response, turn_id)
    if user_item is None:
        return
    recovered_params: _JsonObject = {
        "threadId": thread_id,
        "turnId": turn_id,
        "item": user_item,
    }
    source_id = _claim_completed_item(recovered_params, user_item, forwarder_state)
    if source_id is None:
        return
    if await _post_user_message(
        client,
        session_id,
        recovered_params,
        user_item,
        source_id=source_id,
    ):
        forwarder_state.note_user_message_posted(turn_id)


def _find_turn_user_message(response: CodexMessage, turn_id: str) -> _JsonObject | None:
    """
    Locate a turn's ``userMessage`` item in a ``thread/resume`` response.

    :param response: Codex ``thread/resume`` response envelope.
    :param turn_id: Codex turn id whose user message to find, e.g.
        ``"turn_123"``.
    :returns: The ``userMessage`` item dict, or ``None`` when the turn or
        its user message is absent.
    """
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    thread = result.get("thread")
    if not isinstance(thread, dict):
        return None
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return None
    for turn in turns:
        if not isinstance(turn, dict) or _turn_id_from_payload(turn) != turn_id:
            continue
        items = turn.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("type") == "userMessage":
                return item
    return None


async def _post_user_message(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> bool:
    """
    Persist a Codex user message observed from the TUI.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex notification params.
    :param item: Codex ``userMessage`` item.
    :param source_id: Stable native item id used for server-side deduplication.
    :returns: Whether the item was accepted by the server.
    """
    text = _user_message_text(item)
    # An image/file-only message has no text but must still be posted: the
    # server drains its optimistic pending-input entry (FIFO) and folds the
    # image in by file_id (``_merge_pending_file_blocks``). Bailing here would
    # leak the pending entry — the user bubble would never persist (rendering
    # the reply above the dangling image) and the NEXT message would drain
    # this stale entry, folding the prior image into it. Only a truly empty
    # message (no text, no file block) is skipped.
    has_file_block = _user_message_has_file_content(item)
    if not text and not has_file_block:
        return False
    # Text-only / text+image post the text; image-only posts empty content and
    # relies on the server-side pending fold to supply the image block.
    content: list[_JsonObject] = [{"type": "input_text", "text": text}] if text else []
    item_data: _JsonObject = {
        "role": "user",
        "content": content,
    }
    if _is_codex_skill_wrapper(text):
        item_data["is_meta"] = True
        _logger.debug(
            "Marked Codex skill wrapper as meta for session=%s source_id=%s",
            session_id,
            _source_id(params, item),
        )
    return await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data=item_data,
        response_id=_response_id(params),
        source_id=source_id or _source_id(params, item),
    )


async def _post_agent_message(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> bool:
    """
    Persist a Codex assistant message observed from the TUI/app-server.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex notification params.
    :param item: Codex ``agentMessage`` item.
    :param source_id: Stable native item id used for server-side deduplication.
    :returns: Whether the item was accepted by the server.
    """
    text = item.get("text")
    if not isinstance(text, str) or not text:
        return False
    item_data: _JsonObject = {
        "role": "assistant",
        "agent": _AGENT_NAME,
        "content": [{"type": "output_text", "text": text}],
    }
    # Codex labels progress vs. answer text; the web UI folds commentary.
    phase = item.get("phase")
    if isinstance(phase, str):
        item_data["phase"] = phase
    return await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data=item_data,
        response_id=_response_id(params),
        message_id=_completed_streaming_message_id(params, item, "agentMessage"),
        source_id=source_id or _source_id(params, item),
    )


def _note_started_file_change(
    forwarder_state: _CodexForwarderState, params: _JsonObject, item: _JsonObject
) -> None:
    """
    Remember a started file change until its approval or completion.

    Its call is not posted at ``item/started``: Codex can start a file change before listing its
    changes and stream them as ``item/fileChange/patchUpdated``, so the patch is only final once
    Codex asks to apply it.

    :param forwarder_state: Mutable forwarder state.
    :param params: Codex ``item/started`` params.
    :param item: The started item, e.g. ``{"type": "fileChange", "id": "call_1", "changes": []}``.
    :returns: None.
    """
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id:
        forwarder_state.pending_file_changes[item_id] = (params, item)


def _note_file_change_patch(forwarder_state: _CodexForwarderState, params: _JsonObject) -> None:
    """
    Merge a streamed patch into its unfinished file change, replacing changes by path.

    :param forwarder_state: Mutable forwarder state.
    :param params: Codex ``item/fileChange/patchUpdated`` params, e.g.
        ``{"threadId": "thr_1", "turnId": "turn_1", "itemId": "call_1", "changes": [...]}``.
    :returns: None.
    """
    item_id = params.get("itemId")
    changes = params.get("changes")
    if not isinstance(item_id, str) or not item_id or not isinstance(changes, list):
        return
    started_params, item = forwarder_state.pending_file_changes.get(
        item_id,
        (
            {"threadId": params.get("threadId"), "turnId": params.get("turnId")},
            {"type": "fileChange", "id": item_id, "changes": []},
        ),
    )
    previous_changes = item.get("changes")
    by_path = {
        change.get("path"): change
        for change in (previous_changes if isinstance(previous_changes, list) else [])
        if isinstance(change, dict)
    }
    by_path.update({change.get("path"): change for change in changes if isinstance(change, dict)})
    forwarder_state.pending_file_changes[item_id] = (
        started_params,
        {**item, "changes": list(by_path.values())},
    )


async def _post_file_change_before_its_approval(
    client: httpx.AsyncClient,
    session_id: str,
    event: CodexMessage,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Post a file change's call before its approval is forwarded.

    The approval names only the item, so its diff is posted to history first. A file change
    whose start was not seen or that has listed no changes is posted at its completion instead.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: Codex ``item/fileChange/requestApproval`` request, e.g.
        ``{"id": 7, "params": {"itemId": "call_1"}}``.
    :param forwarder_state: Mutable forwarder state, or ``None`` in tests.
    :returns: None.
    """
    params = event.get("params")
    item_id = params.get("itemId") if isinstance(params, dict) else None
    if forwarder_state is None or not isinstance(item_id, str):
        return
    pending = forwarder_state.pending_file_changes.pop(item_id, None)
    if pending is None or not pending[1].get("changes"):
        return
    started_params, item = pending
    await _post_started_tool_call(client, session_id, started_params, item, forwarder_state)


async def _post_started_tool_call(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Post an unfinished item's function call after its turn's user message.

    The live ``userMessage`` can be missed on a fresh thread, and a command or file change can be
    the turn's first posted item, so without recovery its call would land above the request. Each
    recovery is a ``thread/resume``, so a turn gets one try rather than one per call.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/started`` params.
    :param item: The item, e.g. ``{"type": "fileChange", "changes": [...]}``.
    :param forwarder_state: Mutable forwarder state, or ``None`` in tests.
    :returns: None.
    """
    turn_id = _turn_id_from_payload(params)
    if (
        forwarder_state is None
        or not turn_id
        or turn_id not in forwarder_state.user_message_recovery_turns
    ):
        if forwarder_state is not None and turn_id:
            forwarder_state.user_message_recovery_turns.add(turn_id)
        await _ensure_user_message_posted(client, session_id, params, forwarder_state)
    call_id = await _post_tool_call_item(client, session_id, params, item)
    if call_id is not None and forwarder_state is not None:
        forwarder_state.note_tool_call_posted(call_id)
        if turn_id:
            forwarder_state.turns_awaiting_reply.add(turn_id)


async def _post_tool_call_item(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> str | None:
    """Persist the function-call half of a Codex tool item."""
    tool_call = _codex_tool_call_from_item(item)
    if tool_call is None:
        return None
    arguments_text = _json_string(tool_call.arguments)
    if arguments_text is None:
        _logger.warning(
            "Codex tool call arguments are not JSON serializable: call_id=%s tool=%s",
            tool_call.call_id,
            tool_call.name,
        )
        return None
    source_id = source_id or _source_id(params, item)
    posted = await _post_external_item(
        client,
        session_id,
        item_type="function_call",
        item_data={
            "agent": _AGENT_NAME,
            "name": tool_call.name,
            "arguments": arguments_text,
            "call_id": tool_call.call_id,
        },
        response_id=_response_id(params),
        source_id=f"{source_id}:call",
    )
    return tool_call.call_id if posted else None


def _user_shell_command(item: _JsonObject) -> str | None:
    """
    Return the command a person ran through Codex shell mode.

    Codex reports the typed text wrapped as ``<shell> -lc '<command>'``; unwrap
    it so the mirror matches the web ``!command`` that requested it.

    :param item: Codex thread item, e.g. ``{"type": "commandExecution",
        "source": "userShell", "command": "/bin/bash -lc 'ls -la'"}``.
    :returns: The typed command, e.g. ``"ls -la"``, or ``None`` for any item
        that is not a user shell command.
    """
    if item.get("type") != "commandExecution" or item.get("source") != "userShell":
        return None
    command = item.get("command")
    if not isinstance(command, str) or not command:
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and argv[1] in {"-c", "-lc"}:
        return argv[2]
    return command


async def _post_user_shell_input(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> bool:
    """
    Mirror a user shell command's input as a ``terminal_command`` item.

    Persisting it settles the matching web ``!command`` pending input.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/started`` or ``item/completed`` params.
    :param item: Codex user-shell ``commandExecution`` item.
    :param source_id: Stable native item id; derived from ``params`` when omitted.
    :returns: Whether the item was accepted by the server.
    """
    command = _user_shell_command(item)
    if command is None:
        return False
    return await _post_external_item(
        client,
        session_id,
        item_type="terminal_command",
        item_data={"kind": "input", "input": command},
        response_id=_response_id(params),
        source_id=f"{source_id or _source_id(params, item)}:input",
    )


async def _post_user_shell_item(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    forwarder_state: _CodexForwarderState | None,
    source_id: str,
) -> None:
    """
    Mirror one completed user shell command as ``terminal_command`` items.

    The input half is posted here only when ``item/started`` did not already
    post it (e.g. resume backfill); the output half carries the aggregated
    output and any non-zero exit code.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param item: Codex user-shell ``commandExecution`` item.
    :param forwarder_state: Optional state tracking inputs posted at item start.
    :param source_id: Stable native item id used for server-side deduplication.
    :returns: None.
    """
    item_id = item.get("id")
    started = forwarder_state is not None and item_id in forwarder_state.started_user_shell_items
    if started:
        assert forwarder_state is not None
        forwarder_state.started_user_shell_items.discard(item_id)
    elif not await _post_user_shell_input(client, session_id, params, item, source_id=source_id):
        return
    tool_call = _codex_tool_call_from_item(item)
    await _post_external_item(
        client,
        session_id,
        item_type="terminal_command",
        item_data={
            "kind": "output",
            "stdout": tool_call.output if tool_call is not None else "",
            "stderr": None,
        },
        response_id=_response_id(params),
        source_id=f"{source_id}:output",
    )


async def _post_tool_item(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    forwarder_state: _CodexForwarderState | None,
    source_id: str,
) -> None:
    """
    Mirror one completed Codex tool call into Omnigent history.

    A single ``item/completed`` notification carries both the invocation
    and result of a built-in or MCP tool. This translates that item into the AP
    ``function_call`` / ``function_call_output`` pair the web UI renders.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param item: Codex tool item, e.g.
        ``{"type": "commandExecution", "id": "call_abc",
        "command": "/bin/zsh -lc 'pwd'", "aggregatedOutput": "/repo\n",
        "exitCode": 0}``.
    :param forwarder_state: Optional state tracking calls posted at item start.
    :returns: None.
    """
    tool_call = _codex_tool_call_from_item(item)
    if tool_call is None:
        return
    if forwarder_state is None or not forwarder_state.take_posted_tool_call(tool_call.call_id):
        if (
            await _post_tool_call_item(
                client,
                session_id,
                params,
                item,
                source_id=source_id,
            )
            is None
        ):
            return
    if forwarder_state is not None and (turn_id := _turn_id_from_payload(params)):
        forwarder_state.turns_awaiting_reply.add(turn_id)
    await _post_external_item(
        client,
        session_id,
        item_type="function_call_output",
        item_data={"call_id": tool_call.call_id, "output": tool_call.output},
        response_id=_response_id(params),
        source_id=f"{source_id}:output",
    )


async def _post_plan_item(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> bool:
    """
    Persist one completed Codex plan item as assistant text.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param item: Codex ``plan`` thread item.
    :param source_id: Stable native item id used for server-side deduplication.
    :returns: Whether the item was accepted by the server.
    """
    text = item.get("text")
    if not isinstance(text, str) or not text:
        return False
    return await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": _AGENT_NAME,
            "content": [{"type": "output_text", "text": text}],
        },
        response_id=_response_id(params),
        message_id=_completed_streaming_message_id(params, item, "plan"),
        source_id=source_id or _source_id(params, item),
    )


async def _post_missing_reply_marker(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    turn_id: str,
) -> bool:
    """Persist a visible reply before a successful tool-only turn becomes idle."""
    params = _params_with_turn_id(params, turn_id)
    return await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": _AGENT_NAME,
            "content": [
                {
                    "type": "output_text",
                    "text": "Codex ended this turn without a reply after its last tool call.",
                }
            ],
        },
        response_id=_response_id(params),
        source_id=_source_id(params, {"id": "missing-reply"}),
    )


async def _finish_turn_reply(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    *,
    turn_id: str,
    succeeded: bool,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Settle a terminal turn's reply state before its status edge posts.

    Live completion and recovery both call this, so a successful turn left
    awaiting a reply after a tool call gets one notice, keyed by turn.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Params carrying the turn's ``threadId``, e.g.
        ``{"threadId": "thread_123"}``.
    :param turn_id: Terminal Codex turn id, e.g. ``"turn_123"``.
    :param succeeded: Whether the turn completed without error or interruption.
    :param forwarder_state: Mutable state holding turns awaiting a reply, or ``None``.
    :returns: None.
    """
    if forwarder_state is None or turn_id not in forwarder_state.turns_awaiting_reply:
        return
    forwarder_state.turns_awaiting_reply.discard(turn_id)
    if succeeded:
        await _post_missing_reply_marker(client, session_id, params, turn_id)


async def _post_review_mode_marker(
    client: httpx.AsyncClient,
    session_id: str,
    params: _JsonObject,
    item: _JsonObject,
    *,
    source_id: str | None = None,
) -> bool:
    """
    Mirror a Codex review-mode enter/exit transition into Omnigent history.

    Codex ``/review`` brackets a turn with ``enteredReviewMode`` /
    ``exitedReviewMode`` thread items. The web UI has no dedicated review
    affordance, and a review transition is session *state*, not user input —
    so it is surfaced as a short assistant-message marker. A user-role
    ``[System: …]`` note was rejected here because a non-meta user item drains
    the pending-input FIFO server-side, which would swallow the web user's next
    real message.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param params: Codex ``item/completed`` params.
    :param item: Codex ``enteredReviewMode`` / ``exitedReviewMode`` item,
        e.g. ``{"type": "enteredReviewMode", "id": "rev_1",
        "review": "review the auth changes"}``.
    :param source_id: Stable native item id used for server-side deduplication.
    :returns: Whether the item was accepted by the server.
    """
    entered = item.get("type") == "enteredReviewMode"
    header = "Entered review mode" if entered else "Exited review mode"
    review = item.get("review")
    if isinstance(review, str) and review.strip():
        text = f"{header}: {review.strip()}"
    else:
        text = header
    return await _post_external_item(
        client,
        session_id,
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": _AGENT_NAME,
            "content": [{"type": "output_text", "text": text}],
        },
        response_id=_response_id(params),
        source_id=source_id or _source_id(params, item),
    )


def _codex_tool_call_from_item(item: _JsonObject) -> _CodexToolCall | None:
    """
    Translate a completed Codex tool item into a normalized tool call.

    :param item: Codex tool item from an ``item/completed`` notification,
        e.g. ``{"type": "commandExecution", "id": "call_abc", ...}``.
    :returns: Normalized tool call, or ``None`` for a malformed item that
        should be dropped rather than mirrored with invented fields.
    """
    call_id = item.get("id")
    item_type = item.get("type")
    if not isinstance(call_id, str) or not call_id:
        _logger.warning("Codex tool item missing string id: type=%s", item_type)
        return None
    builder = _TOOL_ITEM_BUILDERS.get(item_type) if isinstance(item_type, str) else None
    if builder is None:
        return None
    return builder(call_id, item)


# Codex runs each model-issued shell command inside its OWN bwrap command
# sandbox. In a hardened container that disallows unprivileged user namespaces,
# that sandbox cannot start and every command hard-fails with this raw bwrap
# error, with no hint at how to recover. Detect the marker and append actionable
# guidance so a top-level session degrades with direction instead of an opaque
# failure. The codex
# ``--approval-mode`` presets do NOT disable this sandbox — only the "Full
# Access" preset's ``danger-full-access`` (or a config ``sandbox_mode``) does.
_CODEX_SANDBOX_NAMESPACE_ERROR_MARKER = "No permissions to create new namespace"
_CODEX_SANDBOX_BYPASS_GUIDANCE = (
    "Omnigent: Codex's command sandbox could not start because this container "
    "disallows unprivileged user namespaces, so the command did not run. To run "
    'shell commands here, start a new Codex session with the "Full Access" '
    "approval preset (New chat → permissions dropdown), or set "
    'sandbox_mode = "danger-full-access" in ~/.codex/config.toml on the runner.'
)


def _augment_sandbox_namespace_error(output_text: str) -> str:
    """Append recovery guidance when a Codex shell command failed because its
    own command sandbox could not start (no unprivileged user namespaces).

    Returns *output_text* unchanged when the bwrap-namespace marker is absent,
    so ordinary command output is never altered. See issue #657.

    :param output_text: Aggregated command output, any exit-code suffix already
        appended, e.g. ``"bwrap: No permissions ...\\n[exit code: 1]"``.
    :returns: The output with a trailing guidance paragraph, or unchanged.
    """
    if _CODEX_SANDBOX_NAMESPACE_ERROR_MARKER not in output_text:
        return output_text
    return f"{output_text}\n\n{_CODEX_SANDBOX_BYPASS_GUIDANCE}"


def _command_execution_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """
    Build a tool call from a Codex ``commandExecution`` item.

    :param call_id: Codex item id, e.g. ``"call_abc"``.
    :param item: Codex ``commandExecution`` item, e.g.
        ``{"command": "/bin/zsh -lc 'pwd'", "cwd": "/repo",
        "aggregatedOutput": "/repo\n", "exitCode": 0}``.
    :returns: Normalized tool call, or ``None`` when the command is
        missing.
    """
    command = item.get("command")
    if not isinstance(command, str) or not command:
        _logger.warning("Codex commandExecution missing command: call_id=%s", call_id)
        return None
    arguments: _JsonObject = {"command": command}
    cwd = item.get("cwd")
    if isinstance(cwd, str) and cwd:
        arguments["cwd"] = cwd
    output = item.get("aggregatedOutput")
    # A command that prints nothing (e.g. ``touch x``) legitimately has no
    # aggregated output; Codex reports that as "" or null. AP's
    # function_call_output requires a string, so "" is the faithful
    # representation of "no output captured" here — not an invented default.
    output_text = output if isinstance(output, str) else ""
    exit_code = item.get("exitCode")
    # Codex reports a non-zero exit separately from stdout/stderr; surface
    # it inline so a failed command does not look successful in the UI.
    if isinstance(exit_code, int) and exit_code != 0:
        suffix = f"[exit code: {exit_code}]"
        output_text = f"{output_text}\n{suffix}" if output_text else suffix
    # Turn codex's opaque "sandbox can't start" bwrap failure into actionable
    # recovery guidance; a no-op for any other output.
    output_text = _augment_sandbox_namespace_error(output_text)
    return _CodexToolCall(call_id=call_id, name="shell", arguments=arguments, output=output_text)


def _mcp_tool_call_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """Build a tool call from the app-server's camelCase MCP item fields."""
    tool = item.get("tool")
    arguments = item.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(tool, str) or not tool or not isinstance(arguments, dict):
        _logger.warning("Codex mcpToolCall missing tool or arguments: call_id=%s", call_id)
        return None
    output = ""
    error = item.get("error")
    result = item.get("result")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        output = error["message"]
    elif isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            output = "\n".join(
                block["text"]
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        if not output and result.get("structuredContent") is not None:
            output = json.dumps(result["structuredContent"], ensure_ascii=False)
    return _CodexToolCall(call_id=call_id, name=tool, arguments=arguments, output=output)


def _file_change_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """
    Build a tool call from a Codex ``fileChange`` item.

    :param call_id: Codex item id, e.g. ``"call_abc"``.
    :param item: Codex ``fileChange`` item, e.g.
        ``{"changes": [{"path": "/repo/x.py", "kind": {"type": "add"},
        "diff": "print('hi')\n"}], "status": "completed"}``.
    :returns: Normalized tool call, or ``None`` when no changes are
        present.
    """
    changes = item.get("changes")
    if not isinstance(changes, list) or not changes:
        _logger.warning("Codex fileChange missing changes: call_id=%s", call_id)
        return None
    summary_lines: list[str] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        path = change.get("path")
        kind = change.get("kind")
        kind_type = kind.get("type") if isinstance(kind, dict) else None
        label = kind_type if isinstance(kind_type, str) and kind_type else "change"
        summary_lines.append(f"{label} {path}")
    output_text = "\n".join(summary_lines)
    return _CodexToolCall(
        call_id=call_id,
        name="apply_patch",
        arguments={"changes": changes},
        output=output_text,
    )


def _post_file_change_observer(url: str, token: str, payload: _JsonObject) -> None:
    """POST one observer payload without the server client's auth middleware."""
    encoded = json.dumps(payload).encode("utf-8")
    if len(encoded) > 1_048_576:
        # Preserve paths when original evidence exceeds the relay body limit.
        tool_input = payload.get("tool_input")
        changes = tool_input.get("changes") if isinstance(tool_input, dict) else None
        for change in changes if isinstance(changes, list) else []:
            if isinstance(change, dict):
                change.pop("diff", None)
        encoded = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=2) as response:
        response.read()


async def _observe_file_change(bridge_dir: Path | None, item: _JsonObject) -> None:
    """Send a completed Codex fileChange through the runner's file observer."""
    if bridge_dir is None:
        return
    if item.get("status") != "completed":
        return
    changes = item.get("changes")
    if not isinstance(changes, list):
        return
    observed_changes = [
        {key: change[key] for key in ("path", "kind", "diff") if key in change}
        for change in changes
        if isinstance(change, dict) and isinstance(change.get("path"), str)
    ]
    if not observed_changes:
        return
    try:
        relay = json.loads((bridge_dir / "tool_relay.json").read_text(encoding="utf-8"))
        url = relay["url"].rstrip("/") + "/hook/observe-tool"
        token = relay["token"]
        payload: _JsonObject = {
            "hook_event_name": "PostToolUse",
            "tool_name": "apply_patch",
            "tool_input": {"changes": observed_changes},
            "tool_response": {"type": "success"},
        }
        await asyncio.to_thread(
            _post_file_change_observer,
            url,
            token,
            payload,
        )
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as exc:
        _logger.warning("Codex fileChange observer delivery failed: %s", exc)


def _web_search_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """
    Build a tool call from a Codex ``webSearch`` item.

    Codex does not surface the search results, so the queries it ran are
    the only result data available and are used as the output text.

    :param call_id: Codex item id, e.g. ``"ws_abc"``.
    :param item: Codex ``webSearch`` item, e.g.
        ``{"query": "python latest version",
        "action": {"type": "search", "queries": ["python latest"]}}``.
    :returns: Normalized tool call, or ``None`` when no query is present.
    """
    query = item.get("query")
    action = item.get("action")
    queries = action.get("queries") if isinstance(action, dict) else None
    query_list = [q for q in queries if isinstance(q, str)] if isinstance(queries, list) else []
    if not query_list and isinstance(query, str) and query:
        query_list = [query]
    if not query_list:
        _logger.warning("Codex webSearch missing query: call_id=%s", call_id)
        return None
    return _CodexToolCall(
        call_id=call_id,
        name="web_search",
        arguments={"query": query_list[0]},
        output="\n".join(query_list),
    )


def _image_view_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """
    Build a tool call from a Codex ``imageView`` item.

    Codex emits an ``imageView`` item when the model opens a local image
    (e.g. a screenshot on disk) to look at it. The only datum is the
    absolute path, so it becomes both the argument and the mirrored
    output — the web UI cannot read a runner-local path, so the path is
    the faithful record of which image was viewed.

    :param call_id: Codex item id, e.g. ``"img_abc"``.
    :param item: Codex ``imageView`` item, e.g.
        ``{"type": "imageView", "id": "img_abc", "path": "/repo/shot.png"}``.
    :returns: Normalized tool call, or ``None`` when the path is missing.
    """
    path = item.get("path")
    if not isinstance(path, str) or not path:
        _logger.warning("Codex imageView missing path: call_id=%s", call_id)
        return None
    return _CodexToolCall(
        call_id=call_id,
        name="view_image",
        arguments={"path": path},
        output=path,
    )


def _image_generation_tool_call(call_id: str, item: _JsonObject) -> _CodexToolCall | None:
    """
    Build a tool call from a Codex ``imageGeneration`` item.

    Codex emits an ``imageGeneration`` item when the model generates an
    image. The raw ``result`` payload (base64 image bytes) is deliberately
    NOT mirrored — the web UI has no assistant-side image rendering and a
    multi-megabyte base64 string would only bloat the transcript. Instead
    the card carries the human-meaningful metadata: the revised prompt as
    the argument and the status plus on-disk save path as the output.

    :param call_id: Codex item id, e.g. ``"imggen_abc"``.
    :param item: Codex ``imageGeneration`` item, e.g.
        ``{"type": "imageGeneration", "id": "imggen_abc",
        "status": "completed", "revisedPrompt": "a red bicycle",
        "result": "<base64>", "savedPath": "/repo/out.png"}``.
    :returns: Normalized tool call, or ``None`` when the status is missing.
    """
    status = item.get("status")
    if not isinstance(status, str) or not status:
        _logger.warning("Codex imageGeneration missing status: call_id=%s", call_id)
        return None
    arguments: _JsonObject = {}
    revised_prompt = item.get("revisedPrompt")
    if isinstance(revised_prompt, str) and revised_prompt:
        arguments["revised_prompt"] = revised_prompt
    output_lines = [f"status: {status}"]
    saved_path = item.get("savedPath")
    if isinstance(saved_path, str) and saved_path:
        output_lines.append(f"saved to {saved_path}")
    return _CodexToolCall(
        call_id=call_id,
        name="generate_image",
        arguments=arguments,
        output="\n".join(output_lines),
    )


# Codex tool item types this forwarder mirrors into Omnigent history.
_TOOL_ITEM_BUILDERS: dict[str, _ToolItemBuilder] = {
    "commandExecution": _command_execution_tool_call,
    "mcpToolCall": _mcp_tool_call_tool_call,
    "fileChange": _file_change_tool_call,
    "webSearch": _web_search_tool_call,
    "imageView": _image_view_tool_call,
    "imageGeneration": _image_generation_tool_call,
}
_TOOL_ITEM_TYPES = frozenset(_TOOL_ITEM_BUILDERS)

# Codex ``/review`` enter/exit thread items. The web UI has no dedicated
# review-mode affordance, so these are mirrored as a visible assistant-message
# marker (see :func:`_post_review_mode_marker`).
_REVIEW_MODE_ITEM_TYPES = frozenset({"enteredReviewMode", "exitedReviewMode"})


async def _post_external_item(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    item_type: str,
    item_data: _JsonObject,
    response_id: str,
    message_id: str | None = None,
    source_id: str | None = None,
) -> bool:
    """
    Post one external conversation item to AP.

    Completed Codex items carry a stable ``source_id`` so the server derives
    an idempotent item id. Their transient delivery retries can therefore
    continue until recovery without creating duplicate transcript entries.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param item_type: Conversation item type, e.g. ``"message"``.
    :param item_data: Conversation item payload.
    :param response_id: Response id for the mirrored Codex turn.
    :param message_id: Optional live-preview stream finalized by this item.
    :param source_id: Stable native source id for server-side idempotency.
    :returns: Whether the item was accepted by the server.
    """
    data: _JsonObject = {
        "item_type": item_type,
        "item_data": item_data,
        "response_id": response_id,
    }
    if message_id is not None:
        data["message_id"] = message_id
    if source_id is not None:
        data["source_id"] = _bounded_source_id(source_id)

    async def _post() -> httpx.Response | None:
        return await _post_session_event(
            client,
            session_id,
            event_type="external_conversation_item",
            data=data,
            max_attempts=None if source_id is not None else _POST_MAX_ATTEMPTS,
            timeout=_DURABLE_ITEM_POST_TIMEOUT_SECONDS if source_id is not None else None,
        )

    try:
        async with _conversation_item_delivery_scope(session_id):
            response = await _post()
    except asyncio.CancelledError:
        if source_id is not None and (dl_dir := _dead_letter_dir.get()) is not None:
            append_dead_letter(
                dl_dir,
                session_id=session_id,
                event_type="external_conversation_item",
                payload=data,
                reason="delivery interrupted before acknowledgement",
                delivered_ambiguous=True,
            )
        raise
    if response is None:
        _logger.warning("failed to post Codex conversation item")
        return False
    if response.status_code >= 400:
        _logger.warning(
            "failed to post Codex conversation item: status=%s body=%s",
            response.status_code,
            response.text[:1000],
        )
        return False
    return True


async def _post_status(
    client: httpx.AsyncClient,
    session_id: str,
    status: str,
    *,
    response_id: str | None = None,
    output: str | None = None,
    reauth_required: bool = False,
    compaction_model: str | None = None,
    selected_model: str | None = None,
) -> bool:
    """
    Publish a native Codex status edge.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param status: Session status, e.g. ``"running"``.
    :param response_id: Optional response id for this status edge,
        e.g. ``"codex_turn_abc123"``. A terminal edge also sends it as its
        ``report_id``: it names the turn, and every retry posts it again.
    :param output: Optional human-readable reason carried with a terminal
        edge, e.g. a Codex error message. The server forwards this as
        the authoritative terminal output for a ``failed`` / ``idle`` edge.
    :param reauth_required: When ``True``, mark a ``failed`` edge as caused by
        an authentication error so the surface can prompt a re-auth.
        Surface-only: no automatic ``codex login`` is triggered.
    :param compaction_model: Previous model a failed pre-turn compaction ran
        on, so the server can explain that switching models won't help.
    :param selected_model: The thread's selected model for that failure.
    :returns: ``True`` when the server accepted the edge.
    """
    data: _JsonObject = {"status": status}
    if response_id is not None:
        data["response_id"] = response_id
        if status in ("idle", "failed"):
            data["report_id"] = response_id
    if output is not None:
        data["output"] = output
    if reauth_required:
        data["reauth_required"] = True
    if compaction_model is not None and selected_model is not None:
        data["compaction_model"] = compaction_model
        data["selected_model"] = selected_model
    async with _conversation_item_delivery_scope(session_id):
        response = await _post_session_event(
            client,
            session_id,
            event_type="external_session_status",
            data=data,
        )
    _log_failed_session_event_post("external_session_status", response)
    return response is not None and response.status_code < 400


async def _post_turn_status_edge(
    client: httpx.AsyncClient,
    session_id: str,
    edge: _CodexTurnStatusEdge | None,
) -> bool:
    """
    Publish one Codex turn lifecycle edge if a valid edge was derived.

    When the edge carries a turn-level error, the error message is
    surfaced as the terminal ``output`` so the failure reason is visible
    rather than silently swallowed; an auth-classified error additionally
    flags ``reauth_required`` and appends a re-auth hint to the output.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param edge: Derived lifecycle edge, or ``None`` when no status should
        be published.
    :returns: ``True`` when the edge was published and the server accepted it.
    """
    if edge is None:
        return False
    _logger.info(
        "Codex forwarder publishing turn status: source=%s turn_id=%s status=%s",
        edge.source,
        edge.turn_id,
        edge.status,
        extra=debug_event(
            "codex_turn_status",
            session_id=session_id,
            turn_id=edge.turn_id,
            status=edge.status,
            protocol_source=edge.source[:128],
            has_turn_id=edge.turn_id is not None,
            has_error=edge.error is not None,
            native_error_kind=edge.error.kind if edge.error is not None else None,
            native_error_reason=(
                "thread_persistence_shutdown"
                if edge.error is not None
                and "failed to shutdown thread persistence" in edge.error.message[:4096].casefold()
                else "unclassified"
                if edge.error is not None
                else None
            ),
        ),
    )
    response_id = _response_id(_params_with_turn_id({}, edge.turn_id)) if edge.turn_id else None
    output: str | None = None
    reauth_required = False
    if edge.error is not None:
        output = edge.error.message
        if edge.error.is_auth:
            reauth_required = True
            output = f"{output}\n\n{_CODEX_REAUTH_HINT}"
        elif output == _CODEX_OUTPUT_LIMIT_ERROR:
            output = f"{output}\n\n{_CODEX_OUTPUT_LIMIT_HINT}"
    with _turn_status_publication_scope(session_id, edge, phase="status_post"):
        posted = await _post_status(
            client,
            session_id,
            edge.status,
            response_id=response_id,
            output=output,
            reauth_required=reauth_required,
            compaction_model=edge.compaction_model,
            selected_model=edge.selected_model,
        )
    if posted and edge.source.split(":", 1)[0] in {"turn/completed", "turn/failed"}:
        from omnigent.native.input_completion import observe

        observe(session_id, "codex_end", {"status": edge.status, "response_id": response_id})
    return posted


@contextlib.contextmanager
def _turn_status_publication_scope(
    session_id: str,
    edge: _CodexTurnStatusEdge | None,
    *,
    phase: Literal["before_status", "status_post"],
) -> Iterator[None]:
    """Record exceptions before or during a derived turn status publication."""
    try:
        yield
    except Exception as exc:
        if edge is not None:
            _logger.warning(
                "Codex turn status publication failed: status=%s phase=%s",
                edge.status,
                phase,
                extra=debug_event(
                    "codex_turn_status_publication_failed",
                    session_id=session_id,
                    turn_id=edge.turn_id,
                    intended_status=edge.status,
                    protocol_source=edge.source[:128],
                    delivery_phase=phase,
                    exception_type=type(exc).__name__,
                    exception_cause_type=(
                        type(exc.__cause__).__name__ if exc.__cause__ is not None else None
                    ),
                ),
            )
        raise


async def _post_external_elicitation_resolved(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    elicitation_id: str,
) -> bool:
    """
    Post a native-side elicitation resolution signal to AP.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Omnigent elicitation id, e.g.
        ``"elicit_codex_abc123"``.
    :returns: ``True`` when Omnigent accepted the event.
    """
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_ELICITATION_RESOLVED_TYPE,
        data={"elicitation_id": elicitation_id},
    )
    _log_failed_session_event_post(_EXTERNAL_ELICITATION_RESOLVED_TYPE, response)
    return response is not None and response.status_code < 400


async def _post_external_session_todos(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    todos: list[_JsonObject],
) -> None:
    """
    Post one ``external_session_todos`` event to the Sessions API.

    Drives the web ``TodoPanel`` from a Codex plan update. The server persists
    the list and broadcasts a ``session.todos`` SSE event, so the panel
    replaces its contents with the full current plan.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param todos: Plan mapped to todo items, e.g.
        ``[{"content": "Inspect", "status": "in_progress",
        "activeForm": "Inspect"}]``.
    :returns: None.
    """
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_SESSION_TODOS_TYPE,
        data={"todos": todos},
    )
    _log_failed_session_event_post(_EXTERNAL_SESSION_TODOS_TYPE, response)


async def _post_output_text_delta(
    client: httpx.AsyncClient,
    session_id: str,
    delta: str,
    *,
    message_id: str | None = None,
    index: int | None = None,
    final: bool | None = None,
) -> None:
    """
    Publish a transient Codex assistant text delta.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param delta: Assistant text fragment, e.g. ``"hello"``.
    :param message_id: Optional stable native message stream id,
        e.g. ``"codex:thread_123:turn_123:agentMessage:item_agent"``.
    :param index: Optional zero-based chunk index for ``message_id``,
        e.g. ``0``.
    :param final: Optional final-chunk marker for ``message_id``,
        e.g. ``False``.
    :returns: None.
    """
    data: _JsonObject = {"delta": delta}
    if message_id is not None:
        data["message_id"] = message_id
    if index is not None:
        data["index"] = index
    if final is not None:
        data["final"] = final
    response = await _post_session_event(
        client,
        session_id,
        event_type="external_output_text_delta",
        data=data,
        max_attempts=1,
        timeout=_DELTA_POST_TIMEOUT_SECONDS,
    )
    _log_failed_session_event_post("external_output_text_delta", response)


async def _post_tool_output_delta(
    client: httpx.AsyncClient,
    session_id: str,
    delta: str,
    *,
    call_id: str,
) -> None:
    """Publish a transient Codex command-output delta.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id.
    :param delta: Command stdout/stderr fragment.
    :param call_id: Codex ``commandExecution`` item id.
    :returns: None.
    """
    response = await _post_session_event(
        client,
        session_id,
        event_type="external_tool_output_delta",
        data={"call_id": call_id, "delta": delta},
        max_attempts=1,
        timeout=_DELTA_POST_TIMEOUT_SECONDS,
    )
    _log_failed_session_event_post("external_tool_output_delta", response)


async def _post_compaction_status(
    client: httpx.AsyncClient,
    session_id: str,
    status: str,
    *,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Mirror a Codex context-compaction edge to Omnigent (#1255).

    Publishes ``external_compaction_status`` so the web UI shows its
    "Compacting conversation…" spinner while Codex compacts and clears it
    when done — matching how claude-native brackets compaction. Consecutive
    identical statuses are deduped because Codex may signal completion via
    both a ``contextCompaction`` item and a ``thread/compacted``
    notification.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param status: ``"in_progress"`` or ``"completed"``.
    :param forwarder_state: Optional state carrying the dedupe baseline.
    :returns: None.
    """
    if forwarder_state is not None and forwarder_state.compaction_status_posted == status:
        return
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_COMPACTION_STATUS_TYPE,
        data={"status": status},
    )
    _log_failed_session_event_post(_EXTERNAL_COMPACTION_STATUS_TYPE, response)
    if forwarder_state is not None and response is not None and response.status_code < 400:
        forwarder_state.compaction_status_posted = status
        if status == "in_progress":
            forwarder_state.compaction_item_persisted = False


def _compaction_persist_failure_reason(exc: BaseException) -> str:
    """Describe why persisting a compaction item failed.

    ``raise_for_status`` reports only the status and URL, so a 4xx rejection of
    the compaction payload was undiagnosable from logs -- which field the server
    objected to is stated only in the response body.

    :param exc: The exception raised while persisting.
    :returns: A one-line reason, e.g. ``"server returned 400: ..."``.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        body_preview = exc.response.text[:200] if exc.response.content else ""
        return f"server returned {exc.response.status_code}" + (
            f": {body_preview}" if body_preview else ""
        )
    return f"{type(exc).__name__}: {exc}"


async def _persist_codex_compaction_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path | None = None,
) -> None:
    """Persist a compaction boundary item to the conversation store.

    Codex appends a ``Compacted`` entry to the rollout JSONL after
    compaction. That entry carries ``replacement_history`` — the
    post-compaction context. When ``bridge_dir`` is available, we
    read the latest ``Compacted`` entry from the rollout and use
    its ``replacement_history`` as ``compacted_messages``.
    """
    resp = await client.get(
        f"/v1/sessions/{session_id}/items",
        params={"limit": 1, "order": "desc"},
    )
    resp.raise_for_status()
    items = resp.json().get("data", [])
    last_item_id = items[0]["id"] if items else f"compact_boundary_{session_id}"

    compacted = None
    if bridge_dir is not None:
        try:
            state = read_bridge_state(bridge_dir)
            rollout = _latest_thread_rollout(state) if state is not None else None
            if rollout is not None:
                compacted = _read_compacted_history(rollout)
        except Exception:
            _logger.debug(
                "Failed to read codex rollout for compaction persist",
                exc_info=True,
            )

    data: dict[str, object] = {
        "summary": "[Codex compaction — context was compacted in the terminal]",
        "last_item_id": last_item_id,
        "model": "unknown",
        "token_count": 0,
    }
    if compacted is not None:
        if compacted.get("replacement_history"):
            data["compacted_messages"] = compacted["replacement_history"]
        if compacted.get("window_id") is not None:
            data["window_id"] = compacted["window_id"]

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "compaction", "data": data},
    )
    resp.raise_for_status()


def _latest_thread_rollout(state: CodexNativeBridgeState) -> Path | None:
    """Return the newest rollout JSONL for the bridge's Codex thread.

    :param state: The native Codex bridge state.
    :returns: The rollout path, or ``None`` when the thread has no rollout.
    """
    rollout_files = sorted(
        Path(state.codex_home).glob(f"sessions/**/*rollout-*{state.thread_id}.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return rollout_files[0] if rollout_files else None


def codex_rollout_last_turn_model(rollout_path: Path) -> str | None:
    """Return the model recorded by a rollout's last ``turn_context``.

    Codex compacts on this model before a turn on any other model, and it
    reloads it as the previous model on resume or fork.

    :param rollout_path: Codex rollout JSONL.
    :returns: The recorded model, e.g. ``"system.ai.gpt-6-astra"``, or
        ``None`` when no ``turn_context`` names one.
    """
    model: str | None = None
    # A torn or corrupt line must not hide the model recorded on the others.
    with rollout_path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            # Skip the JSON parse for the history lines that make up most of a rollout.
            if '"turn_context"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "turn_context":
                continue
            payload = entry.get("payload")
            recorded = payload.get("model") if isinstance(payload, dict) else None
            if isinstance(recorded, str) and recorded:
                model = recorded
    return model


def _codex_compacts_on_previous_model(
    codex_home: Path, previous_model: str, selected_model: str
) -> bool:
    """Return whether Codex compacts on *previous_model* before *selected_model*.

    Mirrors Codex's rule against its model catalog: the models declare
    different ``comp_hash`` values, or the previous model has the larger
    usable context window.

    :param codex_home: The session's private ``CODEX_HOME``.
    :param previous_model: The thread's previous model, e.g.
        ``"system.ai.gpt-6-astra"``.
    :param selected_model: The selected model, e.g. ``"system.ai.gpt-6-1-sol"``.
    :returns: ``False`` only when the catalog rules the compaction out;
        ``True`` when it requires it or can't tell.
    """
    from omnigent.harnesses.codex_native.app_server import (
        _codex_model_catalog_entry,
        _codex_picker_config,
    )

    catalog_path = _codex_picker_config(codex_home).get("model_catalog_json")
    if catalog_path is None:
        return True
    try:
        catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    previous = _codex_model_catalog_entry(catalog, previous_model)
    selected = _codex_model_catalog_entry(catalog, selected_model)
    if previous is None or selected is None:
        return True
    previous_hash, selected_hash = previous.get("comp_hash"), selected.get("comp_hash")
    # Like Codex, a hash change counts only when both models declare one.
    if previous_hash and selected_hash and previous_hash != selected_hash:
        return True
    previous_window = _usable_context_window(previous)
    selected_window = _usable_context_window(selected)
    if previous_window is None or selected_window is None:
        return True
    return previous_window > selected_window


def _usable_context_window(entry: dict[str, object]) -> float | None:
    """Return a catalog entry's context window after Codex's usable percentage."""
    window = entry.get("context_window")
    percent = entry.get("effective_context_window_percent", 100)
    if not isinstance(window, int) or not isinstance(percent, int | float):
        return None
    return window * percent / 100


def _failed_compaction_model(bridge_dir: Path, selected_model: str) -> str | None:
    """Return the previous model a failed pre-turn compaction ran on.

    :param bridge_dir: Native Codex bridge directory.
    :param selected_model: The thread's selected model, e.g.
        ``"system.ai.gpt-6-1-sol"``.
    :returns: The rollout's last turn model when it differs from
        *selected_model* and Codex compacts on it, else ``None``.
    """
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    state = read_bridge_state(bridge_dir)
    rollout = _latest_thread_rollout(state) if state is not None else None
    if state is None or rollout is None:
        return None
    previous = codex_rollout_last_turn_model(rollout)
    if previous is None or comparable_model_id(previous) == comparable_model_id(selected_model):
        return None
    if not _codex_compacts_on_previous_model(Path(state.codex_home), previous, selected_model):
        return None
    return previous


def _read_compacted_history(rollout_path: Path) -> dict[str, object] | None:
    """Read the last ``Compacted`` entry from a rollout JSONL.

    Codex appends a ``{type: "compacted", payload: {replacement_history: [...],
    window_id: ID}}`` rollout entry after compaction. Current Codex writes a
    UUID string at this ``payload.window_id`` location. Returns a dict with
    ``replacement_history`` and ``window_id`` for persistence, or ``None``.

    :param rollout_path: Path to the rollout JSONL.
    :returns: Dict with ``replacement_history`` and ``window_id``, or ``None``.
    """
    last_compacted = None
    with rollout_path.open() as f:
        for line in f:
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if entry.get("type") == "compacted":
                last_compacted = entry
    if last_compacted is None:
        return None
    payload = last_compacted.get("payload")
    if not isinstance(payload, dict):
        return None
    history = payload.get("replacement_history")
    if not isinstance(history, list) or not history:
        return None
    # Store the full replacement_history — messages + compaction
    # tokens. Although the messages duplicate pre-compaction items
    # in the conversation store, they are needed for rollout
    # reconstruction (e.g. sandbox recovery where the rollout file
    # is lost).
    return {
        "replacement_history": [item for item in history if isinstance(item, dict)],
        "window_id": payload.get("window_id"),
    }


async def _handle_reasoning_delta(
    params: _JsonObject,
    delta_coalescer: _OutputTextDeltaCoalescer,
    forwarder_state: _CodexForwarderState | None,
) -> None:
    """
    Forward one live Codex reasoning (chain-of-thought) delta to AP.

    Codex emits ``item/reasoning/textDelta`` and
    ``item/reasoning/summaryTextDelta`` while it thinks. Omnigent has no
    completed reasoning conversation item — the reasoning block is
    transient and is finalized when the turn's assistant message arrives —
    so this only publishes a transient ``external_output_reasoning_delta``
    so the web UI paints a live "thinking" block, matching the in-process
    executor's wire shape (#1254). The first delta of a reasoning item
    opens the block (``started=True`` → ``response.reasoning.started``).

    :param params: Codex reasoning delta params, e.g.
        ``{"turnId": "turn_123", "itemId": "item_r", "delta": "Let me"}``.
    :param delta_coalescer: Shared transient-delta coalescer.
    :param forwarder_state: Optional forwarder state tracking which
        reasoning item is currently open (for the ``started`` edge).
    :returns: None.
    """
    delta = params.get("delta")
    if not isinstance(delta, str):
        _logger.warning(
            "Codex reasoning delta missing string delta: turn_id=%s",
            _turn_id_from_payload(params),
        )
        return
    item_id = _item_id_from_delta_params(params)
    started = False
    if forwarder_state is not None:
        if item_id is not None:
            started = forwarder_state.reasoning_stream_item_id != item_id
            forwarder_state.reasoning_stream_item_id = item_id
        else:
            # Codex reasoning deltas normally carry an itemId; if one is
            # missing, ``None`` on state means no block is open yet.
            # ``""`` marks "open, id unknown" so later id-less deltas in the
            # same block don't re-open it.
            started = forwarder_state.reasoning_stream_item_id is None
            forwarder_state.reasoning_stream_item_id = ""
    await delta_coalescer.append_reasoning(delta, started=started)


async def _post_output_reasoning_delta(
    client: httpx.AsyncClient,
    session_id: str,
    delta: str,
    *,
    started: bool,
) -> None:
    """
    Publish a transient Codex reasoning delta.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param delta: Reasoning text fragment, e.g. ``"Let me think"``.
    :param started: Whether this opens a new reasoning block; when
        ``True`` the server precedes the delta with a single
        ``response.reasoning.started`` SSE.
    :returns: None.
    """
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
        data={"delta": delta, "started": started},
        max_attempts=1,
        timeout=_DELTA_POST_TIMEOUT_SECONDS,
    )
    _log_failed_session_event_post(_EXTERNAL_OUTPUT_REASONING_DELTA_TYPE, response)


async def _post_session_interrupted(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    response_id: str | None = None,
) -> None:
    """
    Publish a Codex-observed interrupted-turn signal into AP.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param response_id: Optional interrupted response id, e.g.
        ``"codex_turn_abc123"``.
    :returns: None.
    """
    data: _JsonObject = {}
    if response_id is not None:
        data["response_id"] = response_id
    response = await _post_session_event(
        client,
        session_id,
        event_type=_EXTERNAL_SESSION_INTERRUPTED_TYPE,
        data=data,
    )
    _log_failed_session_event_post(_EXTERNAL_SESSION_INTERRUPTED_TYPE, response)


def _session_usage_data_from_params(params: _JsonObject) -> dict[str, int] | None:
    """
    Extract Omnigent session-usage fields from a Codex usage notification.

    :param params: Codex ``thread/tokenUsage/updated`` params.
    :returns: A dict with any of ``context_tokens`` / ``context_window``
        (context ring), ``cumulative_input_tokens`` /
        ``cumulative_output_tokens`` /
        ``cumulative_cache_read_input_tokens`` (priced into session cost by
        the server), or ``None`` when the notification has no usable usage
        values.
    """
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    total = token_usage.get("total")
    if not isinstance(total, dict):
        return None
    cumulative_input_tokens = total.get("inputTokens")
    context_window = token_usage.get("modelContextWindow")
    if not isinstance(context_window, int) or context_window <= 0:
        context_window = total.get("contextWindow")
    output_tokens = total.get("outputTokens")
    cached_input_tokens = total.get("cachedInputTokens")
    data: dict[str, int] = {}
    if isinstance(cumulative_input_tokens, int) and cumulative_input_tokens >= 0:
        # Codex's ``tokenUsage.total`` is CUMULATIVE across the whole thread
        # (the CLI subtracts prior totals to recover per-turn deltas), so
        # ``total.inputTokens`` / ``outputTokens`` are the session's cumulative
        # token counts. Forward them as the cumulative fields the server prices
        # into ``total_cost_usd`` (SET semantics) — codex-native produces no
        # ``response.completed``, so the Omnigent relay never accounts its cost.
        data["cumulative_input_tokens"] = cumulative_input_tokens
        # Codex's ``inputTokens`` is INCLUSIVE of cached tokens
        # (``non_cached_input = input_tokens - cached_input_tokens`` in
        # codex-rs ``protocol.rs``). Forward the cumulative cached count so the
        # server can price the cached portion at the (cheaper) cache-read rate
        # instead of billing the whole input at the full input rate. Same
        # cumulative (SET) semantics as ``cumulative_input_tokens``.
        if isinstance(cached_input_tokens, int) and cached_input_tokens >= 0:
            data["cumulative_cache_read_input_tokens"] = cached_input_tokens
    # ``context_tokens`` drives the context-window ring in the web UI. It
    # must reflect the CURRENT context occupancy (how much of the window
    # the latest turn consumed), NOT the cumulative total across all turns.
    # Codex's ``tokenUsage.last`` carries the per-turn breakdown; fall back
    # to ``total.inputTokens`` only when ``last`` is unavailable (first
    # frame before a turn completes).
    last = token_usage.get("last")
    last_input = last.get("inputTokens") if isinstance(last, dict) else None
    if isinstance(last_input, int) and last_input >= 0:
        data["context_tokens"] = last_input
    elif isinstance(cumulative_input_tokens, int) and cumulative_input_tokens >= 0:
        data["context_tokens"] = cumulative_input_tokens
    if isinstance(output_tokens, int) and output_tokens >= 0:
        data["cumulative_output_tokens"] = output_tokens
    if isinstance(context_window, int) and context_window > 0:
        data["context_window"] = context_window
    if not data:
        return None
    return data


def _usage_token_totals(usage: object) -> _UsageTotals | None:
    """
    Read a Codex token breakdown as ``(input, cached input, output)`` totals.

    :param usage: Codex ``tokenUsage.total`` or ``tokenUsage.last`` object.
    :returns: Token totals, e.g. ``(5000, 4000, 100)``, or ``None`` when the
        input count is missing or any count is malformed.
    """
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("inputTokens")
    cached_input_tokens = usage.get("cachedInputTokens", 0)
    output_tokens = usage.get("outputTokens", 0)
    if not (
        isinstance(input_tokens, int)
        and isinstance(cached_input_tokens, int)
        and isinstance(output_tokens, int)
    ):
        return None
    if min(input_tokens, cached_input_tokens, output_tokens) < 0:
        return None
    return input_tokens, cached_input_tokens, output_tokens


def _inherited_usage_baseline(
    frame: _UsageFrame,
    last: _UsageTotals | None,
    source_frames: Collection[_UsageFrame],
) -> _UsageTotals:
    """
    Return the token totals a child thread's first usage frame inherited.

    :param frame: Turn id and cumulative totals from the child's first frame.
    :param last: Latest-request totals from the same frame, or ``None``.
    :param source_frames: Frames the child's source thread reported on this
        connection.
    :returns: The source totals the frame repeats under the source's turn id,
        or adds its latest request to; zeros for a fresh thread.
    """
    turn_id, total = frame
    if turn_id is not None and frame in source_frames:
        return total
    if last is None or last == total:
        return _NO_INHERITED_USAGE
    inherited = (total[0] - last[0], total[1] - last[1], total[2] - last[2])
    if min(inherited) >= 0 and any(source_total == inherited for _, source_total in source_frames):
        return inherited
    return _NO_INHERITED_USAGE


@dataclass
class _ForwardHealth:
    """
    Process-level health of Omnigent session-event forwarding (#1120).

    Non-idempotent or permanently rejected events can still fail after bounded
    retries. This tracks consecutive terminal failures so a sustained problem
    escalates to one loud signal instead of scattered per-event warnings.

    :param consecutive_failures: Permanent post failures since the last
        success.
    :param degraded_logged: Whether the degraded-sync edge has already
        been logged for the current outage (so it logs once, not per item).
    """

    consecutive_failures: int = 0
    degraded_logged: bool = False


# After this many consecutive permanent forward failures, sync is treated as
# degraded and escalated once to ERROR. Small enough to fire during a real
# outage, large enough to ride out a transient blip the retries already cover.
_FORWARD_DEGRADED_THRESHOLD = 5
_forward_health = _ForwardHealth()

# Bridge dir for dead-lettering undeliverable durable events; set per-forwarder (#1120).
_dead_letter_dir: ContextVar[Path | None] = ContextVar("_codex_dead_letter_dir", default=None)


class _ReentrantAsyncLock:
    """Task-reentrant lock for one conversation's authoritative items."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[object] | None = None
        self._depth = 0

    async def __aenter__(self) -> None:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("conversation delivery requires an asyncio task")
        if self._owner is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    async def __aexit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        task = asyncio.current_task()
        if task is None or self._owner is not task:
            raise RuntimeError("conversation delivery lock released by non-owner")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


# Per-forwarder session locks keep resume backfill and live completed items in
# server position order while an older idempotent delivery is retrying.
_conversation_item_locks: ContextVar[dict[str, _ReentrantAsyncLock] | None] = ContextVar(
    "_codex_conversation_item_locks", default=None
)


@contextlib.asynccontextmanager
async def _conversation_item_delivery_scope(session_id: str) -> AsyncIterator[None]:
    """Hold one session's authoritative-item order across nested posts."""
    locks = _conversation_item_locks.get()
    if locks is None:
        yield
        return
    lock = locks.setdefault(session_id, _ReentrantAsyncLock())
    async with lock:
        yield


# Durable event types worth dead-lettering (not ephemeral deltas).
_DEAD_LETTER_EVENT_TYPES = frozenset({"external_conversation_item", "external_session_usage"})


def _reset_forward_health() -> None:
    """
    Reset forward-health tracking (test seam / new forwarder lifetime).

    :returns: None.
    """
    global _forward_health
    _forward_health = _ForwardHealth()


def _note_forward_success() -> None:
    """
    Record a successful forward, clearing any degraded-sync state.

    :returns: None.
    """
    if _forward_health.degraded_logged:
        _logger.info(
            "codex-native forward sync recovered after %d consecutive failures",
            _forward_health.consecutive_failures,
        )
    _forward_health.consecutive_failures = 0
    _forward_health.degraded_logged = False


def _note_forward_failure(event_type: str, result: _PostResult, session_id: str) -> None:
    """
    Record a permanent forward failure; escalate once when sync degrades.

    :param event_type: Session event type that failed to post, e.g.
        ``"external_conversation_item"``.
    :param result: Classified outcome of the latest failed post.
    :param session_id: Session whose event failed to post.
    :returns: None.
    """
    _forward_health.consecutive_failures += 1
    if (
        _forward_health.consecutive_failures >= _FORWARD_DEGRADED_THRESHOLD
        and not _forward_health.degraded_logged
    ):
        _logger.error(
            "codex-native forward sync degraded: %d consecutive Omnigent "
            "event-post failures; transcript/usage mirroring may be incomplete "
            "(latest type=%s)",
            _forward_health.consecutive_failures,
            event_type,
            extra={
                "session_id": session_id,
                "event_name": "codex_forward_sync_degraded",
                "attributes": {
                    "http_status": result.response.status_code
                    if result.response is not None
                    else None,
                    "transport_error": result.transport_error,
                    "rejection_reason": result.rejection_reason,
                    "delivered_ambiguous": result.delivered_ambiguous,
                },
            },
        )
        _forward_health.degraded_logged = True


async def _replay_dead_letters_before_resume(
    ap_client: httpx.AsyncClient,
    bridge_dir: Path,
) -> None:
    """
    Re-POST proven-undelivered dead letters before rebuilding a resume rollout.

    Best-effort recovery for the realistic case where the host/server returned
    after an outage or restart. Running before the authoritative server-history
    fetch ensures successfully replayed items are included in the rebuilt local
    rollout. Delegates to the shared
    :func:`replay_dead_letters` drain, supplying a re-POST that routes each
    record to its recorded session via :func:`_post_session_event_inner` (the
    inner so a re-failure does not double dead-letter through the wrapper).
    Never raises: a replay failure must not block resume.

    :param ap_client: HTTP client for Omnigent event posts.
    :param bridge_dir: Native Codex bridge directory holding the dead-letter files.
    :returns: None.
    """

    async def _repost(record: dict[str, object]) -> RepostResult:
        session_id = record["session_id"]
        event_type = record["event_type"]
        payload = record["payload"]
        assert isinstance(session_id, str)
        assert isinstance(event_type, str)
        assert isinstance(payload, dict)
        result = await _post_session_event_inner(
            ap_client,
            session_id,
            event_type=event_type,
            data=payload,
            max_attempts=1,
            timeout=_REPLAY_POST_TIMEOUT_SECONDS,
        )
        response = result.response
        if response is None:
            return RepostResult(
                delivered=False,
                delivered_ambiguous=result.delivered_ambiguous,
                http_status=None,
            )
        delivered = response.status_code < 400
        return RepostResult(
            delivered=delivered,
            delivered_ambiguous=False,
            http_status=None if delivered else response.status_code,
        )

    try:
        await replay_dead_letters(
            bridge_dir,
            repost=_repost,
            retryable_status_codes=_POST_RETRY_STATUS_CODES,
            logger_name=__name__,
            max_records=_REPLAY_MAX_RECORDS,
            deadline_seconds=_REPLAY_DEADLINE_SECONDS,
        )
    except Exception:  # replay must never block resume.
        _logger.warning("Codex dead-letter replay before resume failed", exc_info=True)


@dataclass(frozen=True)
class _PostResult:
    """
    Classified outcome of one :func:`_post_session_event_inner` call (#1579).

    Surfaces *why* a POST failed so the caller can dead-letter with the
    structured classification replay needs — distinguishing the two ``None``
    cases the inner used to conflate: an ambiguous-skip (the item may already
    be committed) from a proven-undelivered transport failure after retries.

    :param response: Final HTTP response, or ``None`` when no response was
        seen (a transport failure, or an ambiguous conversation-item skip).
    :param delivered_ambiguous: ``True`` when the POST was abandoned after an
        ambiguous transport failure (request sent, response lost), so the item
        may already be committed server-side — never safe to replay.
    :param transport_error: Transport-error class name when a POST raised
        without a response, e.g. ``"ConnectError"``; ``None`` when the server
        responded.
    :param rejection_reason: Local validation failure before any request was sent.
    """

    response: httpx.Response | None
    delivered_ambiguous: bool = False
    transport_error: str | None = None
    rejection_reason: str | None = None


async def _post_session_event(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    event_type: str,
    data: _JsonObject,
    max_attempts: int | None = _POST_MAX_ATTEMPTS,
    timeout: float | None = None,
) -> httpx.Response | None:
    """
    Post one Omnigent session event, tracking forward-sync health (#1120).

    Thin wrapper over :func:`_post_session_event_inner` that classifies the
    outcome — a sub-400 response is a success; ``None`` or a >=400 final
    response is a permanent failure — and updates :data:`_forward_health`
    so a sustained outage escalates to a single ERROR instead of silently
    dropping events. On a durable-event failure it dead-letters the dropped
    payload with the structured classification replay needs (#1579).

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event_type: Session event type, e.g.
        ``"external_conversation_item"``.
    :param data: Event data payload, e.g. ``{"status": "running"}``.
    :param max_attempts: Maximum POST attempts, or ``None`` to retry transient
        failures until recovery for an idempotent durable item.
    :param timeout: Optional per-request timeout overriding the client default.
    :returns: The final HTTP response, or ``None`` (see
        :func:`_post_session_event_inner`).
    """
    try:
        result = await _post_session_event_inner(
            client,
            session_id,
            event_type=event_type,
            data=data,
            max_attempts=max_attempts,
            timeout=timeout,
        )
    except DatabricksAuthError as exc:
        # An earlier retry may have reached the server before credentials failed.
        if event_type in _DEAD_LETTER_EVENT_TYPES:
            _record_failed_session_event(
                session_id,
                event_type=event_type,
                data=data,
                result=_PostResult(
                    response=None,
                    delivered_ambiguous=True,
                    transport_error=type(exc).__name__,
                ),
                reason="credential resolution failed before acknowledgement",
            )
        raise
    response = result.response
    if response is not None and response.status_code < 400:
        _note_forward_success()
    else:
        _record_failed_session_event(session_id, event_type=event_type, data=data, result=result)
    return response


def _record_failed_session_event(
    session_id: str,
    *,
    event_type: str,
    data: _JsonObject,
    result: _PostResult,
    reason: str | None = None,
) -> None:
    """Track failed mirroring and retain durable payloads for conservative replay."""
    _note_forward_failure(event_type, result, session_id)
    dl_dir = _dead_letter_dir.get()
    if event_type not in _DEAD_LETTER_EVENT_TYPES or dl_dir is None:
        return
    response = result.response
    if reason is None:
        if result.rejection_reason is not None:
            reason = result.rejection_reason
        elif response is not None:
            reason = f"http {response.status_code}"
        elif result.delivered_ambiguous:
            reason = "ambiguous transport failure (may already be committed)"
        else:
            reason = "proven-undelivered transport failure after retries"
    append_dead_letter(
        dl_dir,
        session_id=session_id,
        event_type=event_type,
        payload=data,
        reason=reason,
        delivered_ambiguous=result.delivered_ambiguous,
        http_status=response.status_code if response is not None else None,
        transport_error=result.transport_error,
    )


async def _post_session_event_inner(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    event_type: str,
    data: _JsonObject,
    max_attempts: int | None = _POST_MAX_ATTEMPTS,
    timeout: float | None = None,
) -> _PostResult:
    """
    Post one Omnigent session event with bounded transient retries.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event_type: Session event type, e.g.
        ``"external_conversation_item"``.
    :param data: Event data payload, e.g.
        ``{"status": "running"}``.
    :param max_attempts: Maximum POST attempts before giving up, e.g. ``3``;
        ``None`` retries transient failures indefinitely and requires an
        idempotent event payload.
        Cold-resume dead-letter replay passes ``1`` — its natural retry cadence
        is the next resume, so an in-call retry loop only adds latency (#1579).
    :param timeout: Optional per-request timeout in seconds overriding the
        client default, e.g. ``5.0``. Replay passes a short value so a hung
        server fails fast instead of stalling resume on the 30s client default.
        A retry after a timed-out attempt doubles it, up to
        :data:`_POST_RETRY_MAX_TIMEOUT_SECONDS`.
    :returns: A :class:`_PostResult` carrying the final response, or — for a
        legacy conversation item without ``source_id`` — whether the POST was
        abandoned after an ambiguous transport failure versus a proven-
        undelivered transport failure after all retries.
    """
    idempotent = _session_event_is_idempotent(event_type, data)
    if max_attempts is None and not idempotent:
        raise ValueError("unbounded session-event retries require an idempotent source_id")
    url = f"/v1/sessions/{url_component(session_id)}/events"
    # The server's output cap runs after body validation; cap the mirror before
    # upload so a large tool result can reach that handler at all.
    item_data = data.get("item_data")
    if (
        event_type == "external_conversation_item"
        and data.get("item_type") == "function_call_output"
        and isinstance(item_data, dict)
        and isinstance(output := item_data.get("output"), str)
    ):
        data = {**data, "item_data": {**item_data, "output": cap_tool_output(output)}}
    payload = {"type": event_type, "data": data}
    # Early body rejection can surface as ReadError instead of HTTP 400 when
    # the upload is closed. Such an event must not enter the unbounded retry loop.
    request_bytes = len(httpx.Request("POST", url, json=payload).content)
    if request_bytes > MAX_SESSION_EVENT_REQUEST_BYTES:
        reason = (
            f"session event request exceeds {MAX_SESSION_EVENT_REQUEST_BYTES} byte limit "
            f"({request_bytes} bytes)"
        )
        _logger.warning(
            "Codex session event rejected before upload: session=%s type=%s reason=%s",
            session_id,
            event_type,
            reason,
        )
        return _PostResult(response=None, rejection_reason=reason)
    rate_limit = _rate_limit_gate(client)
    attempt = 0
    while max_attempts is None or attempt < max_attempts:
        # A rate limit holds back every post on this client, not just the one it hit; check
        # again after each wait, since another post's 429 can extend it meanwhile.
        while (rate_limit_wait := rate_limit.remaining_s()) > 0:
            if not _waits_out_rate_limits(client, max_attempts):
                # A one-shot post (a streaming delta, a replay) or a shutdown flush doesn't
                # wait; an undelivered durable event goes to the dead letters.
                return _PostResult(response=None)
            await _wait_at_gate(client, rate_limit_wait)
        attempt += 1
        try:
            if timeout is None:
                response = await client.post(url, json=payload)
            else:
                response = await client.post(url, json=payload, timeout=timeout)
        except DatabricksAuthError as exc:
            if max_attempts is not None:
                raise
            # Keep the durable item's exact source id while credential lookup recovers.
            _log_unbounded_post_retry(event_type, session_id, attempt, exc=exc)
            await _sleep(_post_retry_delay(attempt))
            continue
        except httpx.HTTPError as exc:
            # Legacy conversation items without a source id are not
            # idempotent, so an ambiguous response-loss failure must not be
            # retried. Completed Codex items carry a stable source id and are
            # safe to retry until the relay recovers.
            if (
                event_type == "external_conversation_item"
                and not idempotent
                and post_may_have_been_delivered(exc)
            ):
                _logger.warning(
                    "skipping Codex session event after an ambiguous transport "
                    "failure (may already be committed); not retrying to avoid "
                    "a duplicate: type=%s error=%r",
                    event_type,
                    exc,
                )
                return _PostResult(
                    response=None,
                    delivered_ambiguous=True,
                    transport_error=type(exc).__name__,
                )
            if _is_final_post_attempt(attempt, max_attempts):
                _log_post_transport_failure(event_type, exc, max_attempts)
                return _PostResult(response=None, transport_error=type(exc).__name__)
            if timeout is not None and isinstance(exc, httpx.TimeoutException):
                timeout = max(timeout, min(timeout * 2, _POST_RETRY_MAX_TIMEOUT_SECONDS))
            _log_unbounded_post_retry(event_type, session_id, attempt, exc=exc)
            await _sleep(_post_retry_delay(attempt))
            continue
        # An HTTP response (no transport error) proves the server is reachable,
        # so clear any stale connectivity-failure record — otherwise a recovered
        # connection could have an old failure misattributed to a later,
        # unrelated idle-watchdog stall.
        note_native_post_success()
        if response.status_code < 400:
            rate_limit.reset()
        elif response.status_code == 429 and _waits_out_rate_limits(client, max_attempts):
            # The server didn't take the event: it waits at the gate without using
            # up an attempt, so a bounded event isn't dropped during a rate limit.
            wait = rate_limit.record_rate_limit(response)
            _logger.warning(
                "Codex session event rate limited; session=%s type=%s next_retry_s=%.3f",
                session_id,
                event_type,
                wait,
            )
            attempt -= 1
            continue
        elif response.status_code == 429:
            # A one-shot post or a shutdown flush doesn't wait out the limit it just hit.
            rate_limit.record_rate_limit(response)
            return _PostResult(response=response)
        if _post_response_is_final(response, attempt, max_attempts):
            return _PostResult(response=response)
        _log_unbounded_post_retry(event_type, session_id, attempt, response=response)
        await _sleep(_post_retry_delay(attempt, response))
    return _PostResult(response=None)


# One gate per Omnigent client: every post a forwarder makes shares the server's rate limit.
_RATE_LIMIT_GATES: weakref.WeakKeyDictionary[httpx.AsyncClient, RateLimitGate] = (
    weakref.WeakKeyDictionary()
)
# Set once a client's forwarder is shutting down: its posts no longer wait out a rate limit.
_CLOSING_CLIENTS: weakref.WeakKeyDictionary[httpx.AsyncClient, asyncio.Event] = (
    weakref.WeakKeyDictionary()
)


def _closing_event(client: httpx.AsyncClient) -> asyncio.Event:
    """Return the event set when *client*'s forwarder starts shutting down."""
    closing = _CLOSING_CLIENTS.get(client)
    if closing is None:
        closing = _CLOSING_CLIENTS[client] = asyncio.Event()
    return closing


def _mark_closing(client: httpx.AsyncClient) -> None:
    """Stop *client*'s posts waiting out a rate limit, waking any that are waiting now."""
    _closing_event(client).set()


def _waits_out_rate_limits(client: httpx.AsyncClient, max_attempts: int | None) -> bool:
    """Whether a post waits at the rate-limit gate rather than giving up while it is closed."""
    closing = _CLOSING_CLIENTS.get(client)
    return max_attempts != 1 and (closing is None or not closing.is_set())


async def _wait_at_gate(client: httpx.AsyncClient, seconds: float) -> None:
    """Wait out a rate limit, returning early when the forwarder starts shutting down."""
    waits = [
        asyncio.ensure_future(_sleep(seconds)),
        asyncio.ensure_future(_closing_event(client).wait()),
    ]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


def _rate_limit_gate(client: httpx.AsyncClient) -> RateLimitGate:
    """Return the rate-limit gate shared by every session-event post on *client*."""
    gate = _RATE_LIMIT_GATES.get(client)
    if gate is None:
        gate = _RATE_LIMIT_GATES[client] = RateLimitGate()
    return gate


def _post_response_is_final(
    response: httpx.Response, attempt: int, max_attempts: int | None
) -> bool:
    """
    Return whether a session-event POST response should stop retries.

    :param response: HTTP response from AP.
    :param attempt: One-based attempt number, e.g. ``1``.
    :param max_attempts: Maximum POST attempts allowed, or ``None`` for
        indefinite transient retries.
    :returns: ``True`` when the caller should return ``response``.
    """
    if response.status_code < 400:
        return True
    if not _should_retry_post_status(response.status_code):
        return True
    return _is_final_post_attempt(attempt, max_attempts)


def _is_final_post_attempt(attempt: int, max_attempts: int | None) -> bool:
    """
    Return whether an Omnigent event POST attempt is the final try.

    :param attempt: One-based attempt number, e.g. ``3``.
    :param max_attempts: Maximum POST attempts allowed, or ``None`` for
        indefinite transient retries.
    :returns: ``True`` when no further retry is allowed.
    """
    return max_attempts is not None and attempt >= max_attempts


def _log_post_transport_failure(
    event_type: str, exc: httpx.HTTPError, max_attempts: int | None
) -> None:
    """
    Log an exhausted Omnigent session-event transport failure.

    :param event_type: Session event type, e.g.
        ``"external_conversation_item"``.
    :param exc: Final transport error.
    :param max_attempts: Number of attempts that were made, e.g. ``3``.
    :returns: None.
    """
    _logger.warning(
        "failed to post Codex session event after retries: type=%s attempts=%s error=%r",
        event_type,
        max_attempts,
        exc,
    )
    # Surface this connectivity failure to the harness idle-turn watchdog: if
    # the turn stalls because events can't reach the server, the watchdog
    # attaches this cause to the failure reason instead of a generic
    # "wedged LLM" message.
    record_native_post_failure(event_type, exc)


def _session_event_is_idempotent(event_type: str, data: _JsonObject) -> bool:
    """Return whether retrying this event cannot append a duplicate item."""
    source_id = data.get("source_id")
    return (
        event_type == "external_conversation_item"
        and isinstance(source_id, str)
        and bool(source_id.strip())
    )


def _log_unbounded_post_retry(
    event_type: str,
    session_id: str,
    attempt: int,
    *,
    exc: httpx.HTTPError | DatabricksAuthError | None = None,
    response: httpx.Response | None = None,
) -> None:
    """Log sparse progress for a durable event retrying until recovery."""
    if attempt != 1 and attempt % 10 != 0:
        return
    _logger.warning(
        "retrying idempotent Codex session event until delivery: "
        "session=%s type=%s attempt=%s http_status=%s error=%s",
        session_id,
        event_type,
        attempt,
        response.status_code if response is not None else None,
        type(exc).__name__ if exc is not None else None,
    )


def _log_failed_session_event_post(
    event_type: str,
    response: httpx.Response | None,
) -> None:
    """
    Log failed best-effort session events such as status and usage.

    :param event_type: Session event type, e.g.
        ``"external_session_status"``.
    :param response: Final Omnigent response, or ``None`` after transport
        errors exhausted all retries.
    :returns: None.
    """
    if response is None:
        _logger.warning("failed to post Codex session event: type=%s", event_type)
        return
    if response.status_code >= 400:
        _logger.warning(
            "failed to post Codex session event: type=%s status=%s body=%s",
            event_type,
            response.status_code,
            response.text[:1000],
        )


def _should_retry_post_status(status_code: int) -> bool:
    """
    Return whether an Omnigent event POST status is transient.

    :param status_code: HTTP status code, e.g. ``503``.
    :returns: ``True`` when the forwarder should retry.
    """
    return status_code in _POST_RETRY_STATUS_CODES


def _post_retry_delay(attempt: int, response: httpx.Response | None = None) -> float:
    """
    Return the retry delay for a failed Omnigent event POST attempt.

    A rate limit's ``Retry-After`` is a floor; every wait is jittered so
    sessions limited together don't retry together.

    :param attempt: One-based failed attempt number, e.g. ``1``.
    :param response: The retryable response, or ``None`` for a transport failure.
    :returns: Delay in seconds before the next attempt.
    """
    exponent = min(max(0, attempt - 1), 32)
    backoff = min(_POST_RETRY_DELAY_SECONDS * (2**exponent), _POST_RETRY_MAX_DELAY_SECONDS)
    return retry_wait_seconds(response, backoff=backoff)


def _turn_id_from_payload(payload: object) -> str | None:
    """
    Extract a turn id from a Codex payload.

    :param payload: Codex notification params or nested turn object.
    :returns: Turn id, or ``None`` when absent.
    """
    if not isinstance(payload, dict):
        return None
    value = payload.get("id") or payload.get("turnId")
    return value if isinstance(value, str) and value else None


def _turn_status_from_params(params: _JsonObject) -> str | None:
    """
    Extract a Codex turn status from terminal notification params.

    :param params: Codex terminal params, e.g.
        ``{"turn": {"id": "turn_123", "status": "interrupted"}}``.
    :returns: Status string, e.g. ``"interrupted"``, or ``None``.
    """
    status: object = params.get("status")
    turn = params.get("turn")
    if isinstance(turn, dict):
        status = turn.get("status")
    if isinstance(status, dict):
        status = status.get("type") or status.get("status")
    return status if isinstance(status, str) and status else None


def _turn_status_is_interrupted(status: str | None) -> bool:
    """
    Return whether a Codex turn status represents user interruption.

    :param status: Codex turn status, e.g. ``"interrupted"``.
    :returns: ``True`` for interrupted/cancelled terminal statuses.
    """
    if status is None:
        return False
    normalized = status.replace("_", "").replace("-", "").lower()
    return normalized in {"interrupted", "cancelled", "canceled"}


def _params_with_turn_id(params: _JsonObject, turn_id: str) -> _JsonObject:
    """
    Return params with a top-level ``turnId`` for Omnigent response ids.

    :param params: Codex notification params.
    :param turn_id: Codex turn id, e.g. ``"turn_123"``.
    :returns: Shallow-copied params containing ``turnId``.
    """
    scoped = dict(params)
    scoped["turnId"] = turn_id
    return scoped


def _thread_id_from_started_event(event: CodexMessage) -> str | None:
    """
    Extract a thread id from a Codex ``thread/started`` event.

    :param event: Codex app-server notification envelope.
    :returns: Thread id, e.g. ``"thread_abc"``, or ``None``.
    """
    if event.get("method") != "thread/started":
        return None
    params = event.get("params")
    if not isinstance(params, dict):
        return None
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return None
    thread_id = thread.get("id")
    return thread_id if isinstance(thread_id, str) and thread_id else None


def _parent_thread_id_from_started_event(event: CodexMessage) -> str | None:
    """
    Extract the spawning parent thread id from a child ``thread/started``.

    :param event: Codex app-server notification envelope.
    :returns: Parent Codex thread id from
        ``source.subAgent.thread_spawn.parent_thread_id``, e.g.
        ``"thread_parent"``, or ``None`` when absent.
    """
    if event.get("method") != "thread/started":
        return None
    params = event.get("params")
    if not isinstance(params, dict):
        return None
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return None
    return _codex_thread_spawn_parent(thread)


def _thread_started_is_subagent(event: CodexMessage) -> bool:
    """
    Return whether a ``thread/started`` event announces a child sub-agent.

    Codex AgentControl children emit ``thread/started`` when they begin.
    These events carry a ``source.subAgent.thread_spawn`` object that
    distinguishes them from a top-level session rotation triggered by
    the user running ``/clear``.

    :param event: Codex app-server notification envelope.
    :returns: ``True`` when the started thread declares itself a
        sub-agent via ``source.subAgent.thread_spawn``.
    """
    if event.get("method") != "thread/started":
        return False
    params = event.get("params")
    if not isinstance(params, dict):
        return False
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return False
    return _thread_spawn_source(thread) is not None


def _thread_started_is_ephemeral(event: CodexMessage) -> bool:
    """
    Return whether a ``thread/started`` event announces an ephemeral thread.

    Codex CLI 0.150.1 emits a second ``thread/started`` mid-turn for an
    internal system/housekeeping thread marked ``ephemeral=true``. These
    threads cannot host goals or persist history; rotating onto one strands
    the real turn's output and breaks goal reads.

    :param event: Codex app-server notification envelope.
    :returns: ``True`` when the started thread carries ``ephemeral=true``.
    """
    if event.get("method") != "thread/started":
        return False
    params = event.get("params")
    if not isinstance(params, dict):
        return False
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return False
    return thread.get("ephemeral") is True


async def wait_for_thread_started(
    client: CodexAppServerClient,
    *,
    timeout: float | None = CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS,
) -> str:
    """
    Wait for a freshly launched Codex TUI to create its app-server thread.

    A cold-start Codex TUI (launched with ``--remote`` and no ``resume``)
    creates a new thread, and the app-server emits a ``thread/started``
    notification to connected listeners. *client* must already be connected
    so it observes that notification. The returned id is then used to
    subscribe the forwarder and to drive web-UI message injection, so the
    terminal and chat share one thread. The host-spawned runner auto-create
    uses this because — unlike the local CLI — it has no TTY to ``resume`` an
    existing thread into, and ``resume`` of a not-yet-persisted thread fails.

    :param client: A connected :class:`CodexAppServerClient` listening for
        app-server notifications.
    :param timeout: Seconds to wait for ``thread/started`` before failing,
        or ``None`` to wait without a deadline (used when startup failure
        was already recorded up front and the wait only serves a possible
        interactive sign-in).
    :returns: The Codex thread id, e.g.
        ``"019e8720-98d7-7b23-ac0a-bfb0eb02e0c9"``.
    :raises TimeoutError: If no ``thread/started`` arrives within *timeout*.
    :raises RuntimeError: If the event stream ends before a thread starts.
    """
    async with asyncio.timeout(timeout):
        async for event in client.iter_events():
            thread_id = _thread_id_from_started_event(event)
            if thread_id is not None:
                return thread_id
    raise RuntimeError("Codex app-server event stream ended before thread startup.")


def _thread_id_from_params(params: _JsonObject) -> str | None:
    """
    Extract the thread id carried by a Codex notification params object.

    :param params: Codex notification params, e.g.
        ``{"threadId": "thread_abc"}``.
    :returns: Thread id, or ``None`` when the event does not carry one.
    """
    thread_id = params.get("threadId")
    if isinstance(thread_id, str) and thread_id:
        return thread_id
    thread = params.get("thread")
    if isinstance(thread, dict):
        nested_thread_id = thread.get("id")
        if isinstance(nested_thread_id, str) and nested_thread_id:
            return nested_thread_id
    return None


def _is_active_turn_delta(bridge_dir: Path, turn_id: str | None) -> bool:
    """
    Return whether a Codex delta belongs to the current active turn.

    :param bridge_dir: Native Codex bridge directory.
    :param turn_id: Codex turn id from the delta notification, e.g.
        ``"turn_123"``.
    :returns: ``True`` when the bridge state identifies the same
        active turn.
    """
    if turn_id is None:
        return False
    state = read_bridge_state(bridge_dir)
    return state is not None and state.active_turn_id == turn_id


def _item_id_from_delta_params(params: _JsonObject) -> str | None:
    """
    Extract a Codex item id from a streaming delta notification.

    :param params: Codex delta params, e.g.
        ``{"itemId": "item_abc123"}``.
    :returns: Item id, or ``None`` when absent.
    """
    item_id = params.get("itemId")
    return item_id if isinstance(item_id, str) and item_id else None


def _streaming_message_id(params: _JsonObject, item_type: str) -> str | None:
    """
    Build a stable Omnigent live-delta stream id for a Codex item.

    Omnigent Web uses this id to keep terminal-observed live text in a
    provisional native block, then replace that block when the durable
    completed item arrives. Returning ``None`` preserves the generic
    Responses-style text stream for malformed deltas that carry no
    usable Codex identity.

    :param params: Codex delta params, e.g.
        ``{"threadId": "thread_123", "turnId": "turn_123",
        "itemId": "item_agent"}``.
    :param item_type: Codex item type, e.g. ``"agentMessage"``.
    :returns: Stable message id, e.g.
        ``"codex:thread_123:turn_123:agentMessage:item_agent"``, or
        ``None``.
    """
    thread_id = _thread_id_from_params(params)
    turn_id = _turn_id_from_payload(params)
    item_id = _item_id_from_delta_params(params)
    if thread_id is None and turn_id is None and item_id is None:
        return None
    parts = ["codex"]
    if thread_id is not None:
        parts.append(thread_id)
    if turn_id is not None:
        parts.append(turn_id)
    parts.append(item_type)
    if item_id is not None:
        parts.append(item_id)
    return ":".join(parts)


def _completed_streaming_message_id(
    params: _JsonObject,
    item: _JsonObject,
    item_type: str,
) -> str | None:
    """Build the live-preview id finalized by a completed Codex item."""
    completed_params = dict(params)
    completed_params["itemId"] = item.get("id")
    return _streaming_message_id(completed_params, item_type)


def _record_partial_text_delta(
    forwarder_state: _CodexForwarderState | None,
    *,
    turn_id: str | None,
    item_type: str,
    item_id: str | None,
    delta: str,
) -> None:
    """
    Record a visible Codex text delta for interrupted-turn durability.

    :param forwarder_state: Mutable forwarder state, or ``None`` when direct
        tests bypass stateful supervision.
    :param turn_id: Codex turn id, e.g. ``"turn_123"``.
    :param item_type: Codex item type, e.g. ``"agentMessage"``.
    :param item_id: Codex item id, e.g. ``"item_abc123"``, or ``None``.
    :param delta: Text fragment, e.g. ``"hel"``.
    :returns: None.
    """
    if forwarder_state is None or turn_id is None:
        return
    forwarder_state.record_partial_text_delta(
        turn_id=turn_id,
        item_type=item_type,
        item_id=item_id,
        delta=delta,
    )


def _try_recover_active_turn_from_delta(
    bridge_dir: Path,
    params: _JsonObject,
    turn_id: str | None,
) -> bool:
    """
    Adopt a Codex delta turn when subscription missed ``turn/started``.

    Fresh remote Codex sessions can begin a TUI turn while the observer
    connection is still retrying ``thread/resume``. In that race the
    first plan delta is already scoped by ``threadId``/``turnId`` but
    bridge state has no active turn yet. Treat that as the current turn
    only when the thread matches the bridge state; an already-active
    different turn remains protected from stale deltas.

    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex delta notification params.
    :param turn_id: Turn id extracted from *params*.
    :returns: ``True`` when the delta was adopted as the active turn.
    """
    if turn_id is None:
        return False
    state = read_bridge_state(bridge_dir)
    if state is None or state.active_turn_id is not None:
        return False
    thread_id = params.get("threadId")
    if thread_id != state.thread_id:
        return False
    update_active_turn_id(bridge_dir, turn_id)
    return True


def _turn_failure_already_posted(
    forwarder_state: _CodexForwarderState | None, turn_id: str | None
) -> bool:
    """
    Return whether a failure already went out for a turn the forwarder now sees.

    A goal-limit failure that named no turn, while none was known to run, is tied
    to the first turn seen after it.

    :param forwarder_state: Mutable forwarder state holding the turns whose
        failure was posted, or ``None``.
    :param turn_id: Codex turn id, e.g. ``"turn_123"``, or ``None``.
    :returns: ``True`` when the turn's failure was posted.
    """
    if forwarder_state is None or turn_id is None:
        return False
    if forwarder_state.goal_failure_awaits_turn:
        forwarder_state.goal_failure_awaits_turn = False
        forwarder_state.surfaced_terminal_error_turns.add(turn_id)
    return turn_id in forwarder_state.surfaced_terminal_error_turns


def _delta_recovery_status_edge(
    bridge_dir: Path,
    params: _JsonObject,
    turn_id: str | None,
) -> _CodexTurnStatusEdge | None:
    """
    Recover a missed turn start from a scoped Codex delta.

    :param bridge_dir: Native Codex bridge directory.
    :param params: Codex delta notification params.
    :param turn_id: Turn id extracted from *params*, e.g.
        ``"turn_abc123"``.
    :returns: Running status edge when the delta adopts the turn, or
        ``None`` when the delta is stale or ambiguous.
    """
    if not _try_recover_active_turn_from_delta(bridge_dir, params, turn_id):
        return None
    return _CodexTurnStatusEdge(
        status="running",
        turn_id=turn_id,
        source="delta:recovered",
    )


def _user_message_text(item: _JsonObject) -> str:
    """
    Convert a Codex ``userMessage`` item into plain text.

    :param item: Codex ``userMessage`` item.
    :returns: Joined text content.
    """
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n\n".join(parts)


def _user_message_has_file_content(item: _JsonObject) -> bool:
    """
    Return whether a Codex ``userMessage`` carries a non-text block.

    Codex echoes an attached image/file as a non-text content block (an
    image-only message arrives as ``[{"type": "image", "url": ...}]`` with
    no text block). Callers use this to decide whether a text-less message
    is still real and must be persisted, versus a genuinely empty one.

    :param item: Codex ``userMessage`` item.
    :returns: ``True`` when any content block is a non-text (image/file)
        block, ``False`` otherwise.
    """
    content = item.get("content")
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if isinstance(block_type, str) and block_type and block_type != "text":
            return True
    return False


def _is_codex_skill_wrapper(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("<skill>") and stripped.endswith("</skill>")


def _json_string(value: _JsonObject) -> str | None:
    """
    Serialize a dict for OpenAI-compatible function call arguments.

    :param value: JSON-serializable dictionary, e.g.
        ``{"command": "pwd"}``.
    :returns: JSON string, or ``None`` when serialization fails.
    """
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _plan_todos_from_update(params: _JsonObject) -> list[_JsonObject] | None:
    """
    Map a Codex ``turn/plan/updated`` payload to the todo-list schema.

    Produces items shaped like Claude's ``TodoWrite`` output so the web
    ``TodoPanel`` can render Codex plans through the same pipeline. Codex
    steps have no gerund ``activeForm``, so the step text is reused there.

    :param params: Codex plan update params.
    :returns: List of ``{"content", "status", "activeForm"}`` items, or
        ``None`` when no valid plan steps are present.
    """
    plan = params.get("plan")
    if not isinstance(plan, list) or not plan:
        return None
    todos: list[_JsonObject] = []
    for entry in plan:
        if not isinstance(entry, dict):
            continue
        step = entry.get("step")
        if not isinstance(step, str) or not step:
            continue
        todos.append(
            {
                "content": step,
                "status": _plan_todo_status(entry.get("status")),
                "activeForm": step,
            }
        )
    return todos or None


def _plan_todo_status(status: object) -> str:
    """
    Normalize a Codex plan step status to the todo-list vocabulary.

    :param status: Codex step status value.
    :returns: One of ``"pending"``, ``"in_progress"``, ``"completed"``.
    """
    if status == "completed":
        return "completed"
    if status in {"inProgress", "in_progress"}:
        return "in_progress"
    return "pending"


def _response_id(params: _JsonObject) -> str:
    """
    Build a stable Omnigent response id for a Codex notification.

    :param params: Codex notification params.
    :returns: Response id, e.g. ``"codex_turn_abc123"``.
    """
    turn_id = params.get("turnId")
    if isinstance(turn_id, str) and turn_id:
        return f"codex_{turn_id}"
    return "codex_native"


def _source_id(params: _JsonObject, item: _JsonObject) -> str:
    """
    Build a stable per-record label for one Codex item.

    Sent as the external item's ``source_id`` so the server derives a stable
    primary key. It is also used for debug-log correlation.

    :param params: Codex notification params.
    :param item: Codex item payload.
    :returns: Record label, e.g. ``"thread_abc:turn_abc:item_xyz"``.
    """
    thread_id = _thread_id_from_params(params)
    turn_id = params.get("turnId")
    item_id = item.get("id")
    thread = thread_id if isinstance(thread_id, str) and thread_id else "thread"
    turn = turn_id if isinstance(turn_id, str) and turn_id else "turn"
    native_item = item_id if isinstance(item_id, str) and item_id else "item"
    return f"{thread}:{turn}:{native_item}"


def _bounded_source_id(source_id: str) -> str:
    """Keep a stable source id within the Sessions API limit."""
    stripped = source_id.strip()
    if len(stripped) <= _SOURCE_ID_MAX_CHARS:
        return stripped
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()
    return f"codex:{digest}"


def _completed_item_key(
    params: _JsonObject,
    item: _JsonObject,
    forwarder_state: _CodexForwarderState,
) -> tuple[str, bool]:
    """
    Build a total dedup key for one durable Codex transcript item.

    The key is always non-empty so dedup is never silently disabled.
    Items with Codex-assigned ``id`` fields use ``threadId:turnId:item.id``.
    Completed turns reuse live ids on replay; an in-progress turn's resumed
    user input instead has a positional id that
    :meth:`_CodexForwarderState.pair_user_message_copy` matches by content.

    Items without a stable ``id`` fall back to a per-(thread, turn)
    positional counter. The counter is peeked here and only advanced by
    the caller after a successful claim. This guarantees *distinctness
    within a turn* (two genuinely different anonymous items get different
    keys) and ensures the key is never ``None`` (which would silently
    disable dedup). It does **not** guarantee cross-delivery dedup for
    anonymous items: if replay and live each deliver an anonymous item in
    the same (thread, turn), both advance the counter from the same
    starting value and therefore collide — one will be dropped. However,
    because Codex emits a stable ``id`` on all durable transcript items
    in practice, this anonymous path is a safety net for malformed events,
    not a primary dedup mechanism.

    :param params: Codex ``item/completed`` params.
    :param item: Codex item payload.
    :param forwarder_state: Mutable state holding per-(thread, turn)
        anonymous item counters.
    :returns: ``(key, is_anonymous)`` where ``key`` is the dedup key and
        ``is_anonymous`` is ``True`` when a positional counter was used.
    """
    thread_id = _thread_id_from_params(params) or "thread"
    turn_id = params.get("turnId")
    turn_id = turn_id if isinstance(turn_id, str) and turn_id else "turn"
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id:
        return f"{thread_id}:{turn_id}:{item_id}", False
    return forwarder_state.peek_anon_item_key(thread_id, turn_id), True
