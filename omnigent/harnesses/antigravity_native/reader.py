"""RPC read driver for a native Antigravity (agy) session.

This is the read-path driver that replaced the retired transcript-tail forwarder
(``omnigent.antigravity_native_forwarder``, deleted in the Task 12 cutover).
Instead of tailing agy's plaintext JSONL transcript, it polls agy's connect-RPC
``GetCascadeTrajectorySteps`` surface for trajectory steps, maps each new step to
Omnigent conversation items, POSTs them, emits ``external_session_status`` edges
on turn transitions, and hands ``WAITING`` steps (questions / permission asks) to
the Task 8 interaction bridge through an injected callback.

How it differs from the transcript forwarder it supersedes:

* **Read transport is the RPC, not the file.** Steps come from
  :func:`omnigent.harnesses.antigravity_native.rpc.get_trajectory_steps` rather than a byte
  tail. The RPC returns the *full* trajectory step list on every call (a
  snapshot), so the driver de-dups *within the run* by ``(trajectory_id,
  step_index)`` identity and posts only steps it has not yet seen.

* **Replay is idempotent.** A restart re-reads the full trajectory. Each
  conversation item carries a stable ``source_id`` derived from its cascade,
  step identity and item type, so the server's durable item deduplication
  preserves messages and tool pairs without a separate local cursor.

* **The mapper carries the item logic.** :func:`map_step_to_events` is the pure,
  no-delta mapping layer. It deliberately does NOT emit
  status edges — that was always the stateful parser's job. This driver is now
  that stateful layer: it replicates the transcript parser's RUNNING/IDLE
  transition emission (a turn opens on a USER_INPUT step and closes on an
  assistant-text PLANNER_RESPONSE that issues no tool calls, or on native idle
  for a goal turn), deduped so an edge fires only on a real transition.

Discovery mirrors the forwarder's discipline — *poll until ready, never guess*:

1. **Cascade id.** agy mints its own conversation UUID (it ignores the launcher's
   ``ANTIGRAVITY_CONVERSATION_ID``) and the launcher seeds bridge state with an
   ``agy_conv_*`` placeholder until the real id is discovered and persisted. The
   reader polls :func:`read_bridge_state` until ``conversation_id`` is present and
   is NOT a placeholder; that real id is the cascade id (agy uses one UUID for
   both the conversation and the cascade). When the cold-start missed its
   deadline and the placeholder is all there is, the loop also runs the
   placeholder-recovery scan (:func:`_recover_placeholder_cascade`) that adopts
   the TUI-minted cascade a typed turn creates, so discovery cannot deadlock on
   a placeholder nothing else will ever replace.
2. **RPC port.** The reader enumerates candidate agy connect-RPC ports
   (:func:`_candidate_agy_rpc_ports`) and binds the one that confirms it hosts the
   cascade id (:func:`_conversation_matches`). It keeps polling until a port
   confirms ownership — a recycled/foreign port is rejected, never written to.

Everything that touches the network (the RPC client) or the clock (sleeps) is
funnelled through module-level seams so the unit tests drive the loop with a
scripted step source and a captured post sink, no real agy and no real sockets.
The loop is finite under test via an injectable ``stop`` predicate.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import httpx

from omnigent.entities.session_resources import terminal_resource_id
from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
    AntigravityNativeBridgeState,
    agy_conversation_db,
    is_placeholder_conversation_id,
    read_bridge_state,
    read_confirmed_agy_interrupt,
    read_pending_agy_interrupt,
    read_tmux_info,
    record_completed_agy_turn,
    update_conversation_id,
    write_bridge_state,
)
from omnigent.harnesses.antigravity_native.rpc import (
    AntigravityRpcError,
    ColdStartPortLog,
    _candidate_agy_rpc_ports,
    _conversation_matches,
    get_all_cascade_trajectories,
    get_available_models,
    get_trajectory_steps,
    resolve_cold_start_agy_rpc_port,
    stream_agent_state_updates,
)

# ``OutboundEvent`` lives in the mapper module since the Task 12 cutover
# (relocated from the retired transcript forwarder). The reader reuses the SAME
# event shape so the mapped events post identically.
from omnigent.harnesses.antigravity_native.steps import (
    _AGENT_NAME,
    OutboundEvent,
    PendingInteraction,
    _execution_discriminator,
    _is_cancelled_planner_error,
    _is_tool_step,
    _step_index,
    _tool_call_block,
    _tool_call_id,
    _trajectory_id,
    _user_message_event,
    map_step_to_events,
    output_reasoning_delta_event,
    output_text_delta_event,
    pending_interaction,
)
from omnigent.harnesses.claude_native.bridge import url_component
from omnigent.native._native_post_delivery import post_session_event_with_retry
from omnigent.native._native_supersession import (
    clear_replacement_create_body,
    post_clear_supersession,
    unfiled_clear_replacement_body,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

if TYPE_CHECKING:
    from omnigent.harnesses.antigravity_native.interactions import OnCard

_logger = logging.getLogger(__name__)

# Default seconds between RPC polls. The RPC returns a full snapshot each call
# and steps finalize only at DONE (no token streaming), so a sub-second cadence
# keeps the mirror responsive without hammering the loopback server.
_DEFAULT_POLL_INTERVAL_S = 0.25

# Sub-agent mirrors poll their own cascade. Slower than the parent's tick because
# a session can run twenty-odd of them at once (live-verified: 23), and none of
# them streams — they are committed-only, so a sub-second tick buys nothing.
_SUBAGENT_POLL_INTERVAL_S = 1.0

# Consecutive no-new-step polls before a sub-agent whose turn never closed is
# checked against agy's own run status. Generous: a child running a long build
# produces no steps meanwhile, and cutting it short would truncate its
# transcript. The cost of waiting is only how long a stuck badge lingers.
_SUBAGENT_QUIESCENT_POLLS = 60

# Ceiling for that window. agy answering "still running" does not end the mirror
# — a wrong "idle" truncates a transcript, so the status check can only ever
# veto — which makes the window a repeating re-check rather than one grace
# period. It doubles after each veto so a child that never reports idle settles
# to one cheap check every few minutes instead of one a minute all session.
_SUBAGENT_QUIESCENT_POLLS_MAX = 480

# Budget for each card withdrawal when a sub-agent mirror stops, so a server that
# never answers cannot keep the mirror from taking its bridge and descendants down.
_STOP_WITHDRAW_TIMEOUT_S = 5.0

# Default seconds between Task T-G ``/clear``-rotation checks
# (``GetAllCascadeTrajectories``). Coarse on purpose: a ``/clear`` is a rare,
# human-initiated event, so a few seconds of detection latency is fine and keeps
# this off the hot path — far slower than the per-turn poll cadence so it does not
# hammer the loopback RPC.
_DEFAULT_ROTATION_INTERVAL_S = 3.0

# Seconds between placeholder-recovery scans while discovery is parked on the
# launcher placeholder. Coarse like the rotation interval: each scan does a
# pane-scoped port resolve plus a ``GetAllCascadeTrajectories`` fetch.
_PLACEHOLDER_RECOVERY_INTERVAL_S = 3.0

# Backoff between connect-stream re-entries in :func:`_stream_loop`. In steady
# state the re-opened stream blocks awaiting frames, so this delay is paid only
# once per turn-settle (negligible). It bounds a busy-spin if agy ever returns an
# immediate clean trailer repeatedly (plausible right after cold-start before any
# turn, or a transient non-streamable state), which would otherwise re-POST the
# stream at zero delay and pin a CPU — the poll fallback only triggers on an
# exception, never a clean immediate return.
_STREAM_REENTRY_BACKOFF_S = 0.5

# Teardown drain passes for the interaction bridge + chained re-scan tasks. Cancelling
# a bridge stops it scheduling a re-scan and vice versa, so the chain collapses fast;
# a few extra passes give slack without risking an unbounded loop.
_INTERACTION_DRAIN_PASSES = 4

# Re-scan poll retry budget. The bridge-clear re-scan is the sole backstop on the
# healthy-stream path (agy emits no frame while parked on a deferred gate and the poll
# loop is only the failure fallback), so a single swallowed error would strand the gate
# forever. Retry a bounded number of times before giving up.
_INTERACTION_RESCAN_POLL_ATTEMPTS = 3
_INTERACTION_RESCAN_POLL_BACKOFF_S = 0.2

# POST retry policy, kept identical to the transcript forwarder's so mirrored
# items are delivered with the same transient-retry semantics. Conversation
# items persist with a random primary key and are NOT deduped server-side, so an
# ambiguous transport failure is not retried (handled inside
# :func:`post_session_event_with_retry`).
_POST_MAX_ATTEMPTS = 3
_POST_RETRY_DELAY_SECONDS = 0.1
_POST_RETRY_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

# Session-status edge values (mirror the transcript forwarder's vocabulary).
_STATUS_RUNNING = "running"
_STATUS_IDLE = "idle"
# agy's OWN per-cascade run status, published in every ``GetAllCascadeTrajectories``
# summary. This is the authoritative "is this turn over" signal — the step-type
# close detection below only INFERS it, and every agy step type it does not know
# about is a turn that never closes. Live-verified against agy 1.1.8: RUNNING both
# while working AND for the whole time a permission gate is parked (75s observed),
# so IDLE never means "waiting for the human".
_CASCADE_RUN_STATUS_IDLE = "CASCADE_RUN_STATUS_IDLE"
_EXECUTOR_USER_CANCELED = "EXECUTOR_TERMINATION_REASON_USER_CANCELED"
_CASCADE_RUN_STATUS_RUNNING = "CASCADE_RUN_STATUS_RUNNING"
# Consecutive idle observations required before the backstop closes a turn. One
# reading can catch the gap between delivering a turn and agy starting it.
_QUIESCENT_TICKS_TO_CLOSE = 2
# Terminal-failure session status (a valid ``external_session_status``; see the
# ``Literal["idle", "running", "failed"]`` schema). Emitted when an agy turn
# closes on a model/turn ERROR so the web UI shows the turn FAILED instead of a
# clean idle with a silent empty reply (#6).
_STATUS_FAILED = "failed"

# RPC step type/status constants needed for the status-transition heuristic. The
# item-mapping constants live in the mapper; the driver only needs the few it
# keys turn transitions on.
_TYPE_USER_INPUT = "CORTEX_STEP_TYPE_USER_INPUT"
_TYPE_PLANNER_RESPONSE = "CORTEX_STEP_TYPE_PLANNER_RESPONSE"

# Cascade trajectory type in ``GetAllCascadeTrajectories`` summaries. This filters
# non-cascade trajectories out of rotation; it does NOT separate roots from
# children — a subagent reports this same value byte-for-byte, and
# :func:`_summary_is_child_trajectory` (a ``trajectoryMetadata`` test) is what
# excludes children. Live-verified value (agy 1.0.10; see the
# ``get_all_cascade_trajectories`` capture).
_TRAJECTORY_TYPE_CASCADE = "CORTEX_TRAJECTORY_TYPE_CASCADE"

# Step status the STREAM path keys partial text on (Task T-D). A PLANNER_RESPONSE
# step carries its growing partial at ``plannerResponse.modifiedResponse`` while
# ``status == CORTEX_STEP_STATUS_GENERATING`` (``response`` is absent until DONE,
# where ``response == modifiedResponse``). The reader emits incremental
# ``output_text_delta`` events during GENERATING; the committed ``message`` is
# left to the mapper (it gates on DONE itself) once the step settles. The DONE
# constant is intentionally not duplicated here — the mapper owns that gate. See
# design §10.2.
_STATUS_GENERATING = "CORTEX_STEP_STATUS_GENERATING"

# Terminal step statuses — a step in one of these will not produce further
# content, so its identity is safe to record in the de-dup set (see
# :func:`_is_settled`). DONE carries the committed output; ERROR means the step
# failed before producing any. PENDING/RUNNING/WAITING/GENERATING are NOT
# terminal: a tool-result step passes through them before DONE, so recording it
# early would dedup and drop the eventual DONE output.
_STATUS_DONE = "CORTEX_STEP_STATUS_DONE"
_STATUS_ERROR = "CORTEX_STEP_STATUS_ERROR"
_STATUS_CANCELED = "CORTEX_STEP_STATUS_CANCELED"
_TERMINAL_STATUSES = frozenset({_STATUS_DONE, _STATUS_ERROR, _STATUS_CANCELED})

# Dedup key for a step within a run. ``step_index`` is ``None`` for USER_INPUT
# (no trajectory slot) and proto-omitted (treated as ``None`` here) for step 0;
# pairing it with ``trajectory_id`` keeps the key stable per step. The third
# element is a per-turn discriminator used ONLY for a step that has no
# ``step_index``: a USER_INPUT step has a per-conversation-stable
# ``trajectory_id`` and no index, so ``(trajectory_id, None)`` would collide
# across every turn and silently dedup turns ≥2 — folding ``executionId`` /
# ``createdAt`` in keeps each turn distinct (see :func:`_step_key`).
_StepKey = tuple[str | None, int | None, str | None]

# Telemetry event types (design §10.3 + §10.4).
_EXTERNAL_SESSION_USAGE = "external_session_usage"
_EXTERNAL_MODEL_CHANGE = "external_model_change"

# Event that WITHDRAWS a surfaced elicitation whose WAITING step left WAITING
# out-of-band (answered directly in the agy TUI, or agy timed out / auto-resolved
# it). Posting it sets the server's parked-future ``resolved_elsewhere`` flag,
# which (a) returns ``None`` from any in-flight ``request_elicitation`` long-poll
# — so ``bridge_interaction`` does NOT then deliver a stale verdict — and (b)
# clears the web approval card so the chat stops showing "Respond to the pending
# request above to continue." Mirrors cursor-native's
# ``_post_external_elicitation_resolved`` (#1200, direction 2). The reader's own
# web→TUI delivery, by contrast, does NOT post this: the WAITING step there leaves
# WAITING because the bridge ALREADY resolved the card (the human's verdict), so
# the reader must not double-resolve it — see :func:`_maybe_withdraw_interaction`.
_EXTERNAL_ELICITATION_RESOLVED = "external_elicitation_resolved"

# Async callback handed each distinct WAITING interaction. It receives the SAME
# ``cascade_id`` + connect-RPC ``port`` the reader discovered and is using, so the
# Task 8 interaction bridge it drives targets agy's live conversation WITHOUT
# re-discovering them (re-discovery could bind a recycled/foreign port). Args:
# ``(cascade_id, port, pending)``.
OnPendingInteraction = Callable[[str, int, PendingInteraction], Awaitable[None]]
# Builds one sub-agent's interaction handler from ``(child_session_id,
# parent_session_id, on_card)``; ``on_card`` tracks every card the handler posts.
SubagentInteractions = Callable[[str, str | None, "OnCard"], OnPendingInteraction]
StopPredicate = Callable[[], bool]

# Elicitation hook long-poll budget (shared by the runner + CLI reader wiring).
# The ``antigravity-elicitation-request`` hook is a request/reply that blocks on a
# human, so the request timeout is intentionally long (just over a day); a severed
# long-poll (proxy idle cut, restarting server) is re-POSTed within this budget so
# the SAME elicitation re-parks server-side rather than abandoning the approval
# card. The first retry lands inside the server's re-park grace; later retries back
# off. Mirrors the codex forwarder's elicitation re-POST policy.
_AGY_ELICITATION_REQUEST_TIMEOUT_SECONDS = 86405.0
_AGY_ELICITATION_CONNECT_TIMEOUT_SECONDS = 30.0
_AGY_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS = 1.0
_AGY_ELICITATION_RETRY_MAX_BACKOFF_SECONDS = 30.0

# Omnigent client timeout for the reader's event-POST + telemetry traffic (NOT the
# elicitation long-poll, which sets its own per-request timeout above).
_READER_CLIENT_TIMEOUT_SECONDS = 30.0


def _model_usage_from_step(step: dict[str, object]) -> dict[str, object] | None:
    """
    Extract ``modelUsage`` from a PLANNER_RESPONSE DONE step.

    Returns ``None`` when the step has no usable usage data (wrong type, wrong
    status, missing field, or all zero/invalid values).  The design (§10.3)
    specifies that agy encodes all usage counts as STRING ints; we parse them
    defensively — a missing or non-numeric value is treated as 0 and excluded
    from the output unless it contributes.

    :param step: One RPC step dict.
    :returns: A dict with any of ``cumulative_input_tokens`` /
        ``cumulative_output_tokens`` / ``cumulative_cache_read_input_tokens`` /
        ``model`` (raw enum), or ``None`` when the step carries no usage.
    """
    if step.get("type") != _TYPE_PLANNER_RESPONSE or step.get("status") != _STATUS_DONE:
        return None
    metadata = step.get("metadata")
    if not isinstance(metadata, dict):
        return None
    raw_usage = metadata.get("modelUsage")
    if not isinstance(raw_usage, dict):
        return None

    def _to_int(val: object) -> int:
        """Parse a string-encoded int defensively; return 0 on failure."""
        if isinstance(val, int):
            return val
        if isinstance(val, str):
            try:
                return int(val)
            except ValueError:
                return 0
        return 0

    data: dict[str, object] = {}
    input_tokens = _to_int(raw_usage.get("inputTokens"))
    output_tokens = _to_int(raw_usage.get("outputTokens"))
    cache_read = _to_int(raw_usage.get("cacheReadTokens"))
    model_enum = raw_usage.get("model")

    if input_tokens > 0:
        data["cumulative_input_tokens"] = input_tokens
    if output_tokens > 0:
        data["cumulative_output_tokens"] = output_tokens
    if cache_read > 0:
        data["cumulative_cache_read_input_tokens"] = cache_read
    if isinstance(model_enum, str) and model_enum:
        data["model"] = model_enum  # resolved to a catalog id by caller

    if not data:
        return None
    return data


def _requested_model_enum_from_step(step: dict[str, object]) -> str | None:
    """
    Extract the model enum from a USER_INPUT step's plannerConfig.

    The live wire (agy 1.0.10) carries the enum as a STRING at
    ``step.userInput.userConfig.plannerConfig.planModel`` (design §10.4) — the
    same field :func:`send_user_cascade_message` sends. A TUI-origin step using
    the older ``requestedModel.model`` (dict) shape is supported as a fallback.
    Returns ``None`` when the field is absent or the step is not a USER_INPUT.

    :param step: One RPC step dict.
    :returns: The model enum string, e.g. ``"MODEL_PLACEHOLDER_M20"``, or
        ``None`` when absent.
    """
    if step.get("type") != _TYPE_USER_INPUT:
        return None
    user_input = step.get("userInput")
    if not isinstance(user_input, dict):
        return None
    user_config = user_input.get("userConfig")
    if not isinstance(user_config, dict):
        return None
    planner_config = user_config.get("plannerConfig")
    if not isinstance(planner_config, dict):
        return None
    plan_model = planner_config.get("planModel")
    if isinstance(plan_model, str) and plan_model:
        return plan_model
    requested_model = planner_config.get("requestedModel")
    if not isinstance(requested_model, dict):
        return None
    model = requested_model.get("model")
    return model if isinstance(model, str) and model else None


def _resolve_display_name(model_enum: str, catalog: dict[str, object]) -> str:
    """
    Resolve a model enum to its human-readable ``displayName``.

    Iterates the ``catalog["models"]`` dict (live shape from
    :func:`get_available_models`) and returns the first entry whose ``model``
    field matches ``model_enum``. Falls back to the raw enum when the catalog
    is absent, malformed, or does not contain the enum — so an unknown enum is
    always reported rather than silently dropped.

    :param model_enum: agy model enum string, e.g. ``"MODEL_PLACEHOLDER_M20"``.
    :param catalog: Parsed response from ``GetAvailableModels``.
    :returns: The ``displayName`` string, e.g. ``"Gemini 2.5 Flash"``, or the
        raw enum as a fallback.
    """
    models = catalog.get("models")
    if not isinstance(models, dict):
        return model_enum
    for entry in models.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("model") == model_enum:
            display = entry.get("displayName")
            if isinstance(display, str) and display:
                return display
    return model_enum


_MODEL_PAREN_GROUP_RE = re.compile(r"\s*\([^()]*\)\s*")


def _catalog_model_id(display_name: str) -> str:
    """Normalize an agy display name (``"Gemini 3.8 Flash (Medium)"``) to the id the
    server prices with (``"gemini-3.8-flash"``): every parenthetical tier/qualifier
    dropped, lowercased, hyphenated; Claude version dots become hyphens. An unresolved
    raw enum (``MODEL_PLACEHOLDER_M20``) is returned unchanged, since it matches no
    catalog id either way."""
    label = _MODEL_PAREN_GROUP_RE.sub(" ", display_name).strip()
    if not label:
        return display_name
    # An unresolved raw enum (UPPER_SNAKE, e.g. MODEL_PLACEHOLDER_M20) matches no
    # catalog id, so report it verbatim rather than lowercasing it into a
    # different non-id; a human label (even one word) is still normalized.
    if label == display_name and not any(ch.isspace() for ch in label) and "_" in label:
        return display_name
    slug = "-".join(label.lower().split())
    if slug.startswith("claude"):
        slug = slug.replace(".", "-")
    return slug


def _parse_activity_timestamp(value: object) -> datetime | None:
    """
    Parse one ISO-8601 activity timestamp from a cascade summary, robustly.

    agy emits ``lastUserInputTime`` / ``lastModifiedTime`` as ISO-8601 strings
    with a trailing ``Z`` (UTC), e.g. ``"2026-06-23T17:50:29.232919Z"``.
    :func:`datetime.fromisoformat` did not accept a literal ``Z`` before Python
    3.11, so the ``Z`` is normalised to ``+00:00`` first. A naive parse (no
    offset, e.g. a future agy dropping the suffix) is pinned to UTC so all
    comparisons in :func:`_detect_rotated_cascade` are offset-aware and never
    raise ``TypeError`` on a naive/aware mix.

    A missing (``None``), non-string, or malformed value yields ``None`` — the
    caller treats such an entry as having NO activity (not a rotation candidate,
    and a bound entry with no parseable activity blocks rotation), so a parse
    failure can never spuriously rotate.

    :param value: The raw timestamp field from a trajectory summary.
    :returns: An offset-aware UTC :class:`datetime`, or ``None`` when absent or
        unparseable.
    """
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _summary_activity(summary: dict[str, object]) -> datetime | None:
    """
    Return a cascade summary's newest activity time, or ``None`` if never used.

    Activity is the user's last turn (``lastUserInputTime``) when present, else
    the cascade's ``lastModifiedTime``. A freshly ``/clear``-minted cascade has
    BOTH absent (``null``) until its first turn runs, so it reports ``None`` and
    is not yet a rotation candidate — the rotation only fires once the new
    conversation has actually been used, never on the bare mint.

    :param summary: One ``trajectorySummaries`` entry.
    :returns: The newest offset-aware activity :class:`datetime`, or ``None``
        when the cascade has no parseable activity timestamp yet.
    """
    return _parse_activity_timestamp(
        summary.get("lastUserInputTime")
    ) or _parse_activity_timestamp(summary.get("lastModifiedTime"))


def _user_input_step_created_at(step: dict[str, object]) -> str | None:
    """Return the originating USER_INPUT step's timestamp for completion correlation."""
    metadata = step.get("metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("createdAt")
    return value if isinstance(value, str) and _parse_activity_timestamp(value) else None


def _cascade_is_idle(summaries: dict[str, object], bound_cascade_id: str) -> bool:
    """
    Whether agy itself reports the bound cascade as no longer running.

    Reads :data:`_CASCADE_RUN_STATUS_IDLE` from the cascade's own summary rather
    than inferring the turn's end from step types. Missing or malformed entries
    are NOT idle: closing a turn on incomplete information would be worse than
    leaving the step-based close to do it.

    :param summaries: ``trajectorySummaries`` from
        :func:`~omnigent.harnesses.antigravity_native.rpc.get_all_cascade_trajectories`.
    :param bound_cascade_id: The cascade this reader is bound to.
    :returns: ``True`` only on an explicit idle status for the bound cascade.
    """
    summary = summaries.get(bound_cascade_id)
    if not isinstance(summary, dict):
        return False
    return summary.get("status") == _CASCADE_RUN_STATUS_IDLE


def _summary_is_child_trajectory(cascade_id: str, summary: dict[str, object]) -> bool:
    """
    Whether a cascade summary describes a SUBAGENT (child) conversation.

    agy spawns each subagent as its own conversation that reports
    ``trajectoryType == CORTEX_TRAJECTORY_TYPE_CASCADE`` — byte-identical to a real
    root — so the type alone cannot tell them apart (live-verified, agy 1.1.9).
    The distinction lives in ``trajectoryMetadata``, where a child carries a
    ``parentConversationId`` and a ``rootConversationId`` pointing at its PARENT,
    while a root's ``rootConversationId`` is its own id:

    .. code-block:: text

        root:  {"rootConversationId": "<self>"}
        child: {"parentConversationId": "<parent>", "rootConversationId": "<parent>",
                "nestingDepth": 1, "subagentSpec": {...}}

    This matters because a subagent is ALWAYS more recently active than the parent
    idling while it works, so without this test every spawned subagent looks like a
    ``/clear`` rotation — promoting a sub-conversation to a new top-level session
    and dragging the agy pane onto it.

    Fail-open: a summary with no (or malformed) metadata is NOT treated as a child,
    so a genuine ``/clear`` on an agy build that omits these fields still rotates.

    :param cascade_id: The summary's own key (its conversation id).
    :param summary: One ``trajectorySummaries`` entry.
    :returns: ``True`` when the entry is a subagent/child trajectory.
    """
    metadata = summary.get("trajectoryMetadata")
    if not isinstance(metadata, dict):
        return False
    parent = metadata.get("parentConversationId")
    if isinstance(parent, str) and parent:
        return True
    root = metadata.get("rootConversationId")
    return isinstance(root, str) and bool(root) and root != cascade_id


def _is_root_cascade(cascade_id: str, summary: dict[str, object]) -> bool:
    """Return whether a trajectory summary is a root cascade rather than a subagent child."""
    if summary.get("trajectoryType") != _TRAJECTORY_TYPE_CASCADE:
        return False
    return not _summary_is_child_trajectory(cascade_id, summary)


def _detect_rotated_cascade(summaries: dict[str, object], bound_cascade_id: str) -> str | None:
    """
    Return the id of a newer-active root cascade than the bound one, else ``None``.

    The pure core of Task T-G ``/clear``-rotation detection. A TUI ``/clear`` mints
    a NEW root cascade and leaves the bound one idle; the new cascade is invisible
    to the bound ``StreamAgentStateUpdates`` stream (bound to one cascade) but
    appears here in ``GetAllCascadeTrajectories`` as a more-recently-active sibling.

    Selection:

    * Consider ONLY root cascades. Two independent filters get there: the
      ``trajectoryType`` test drops non-cascade trajectories, and
      :func:`_summary_is_child_trajectory` drops subagents — which report the
      SAME ``trajectoryType`` as a root and are told apart by their
      ``trajectoryMetadata``. A child is never a rotation target (rotating to it
      would mirror a sub-conversation, not the user's top-level one).
    * The "current" cascade is the one with the newest activity timestamp
      (:func:`_summary_activity`: ``lastUserInputTime`` preferred, else
      ``lastModifiedTime``). An entry with NO parseable activity (a bare ``/clear``
      mint, both timestamps ``null``) is not a candidate.
    * Rotate ONLY when the current cascade is BOTH a different id than the bound
      one AND strictly more recently active than the bound cascade's OWN activity.
      The bound entry's activity is looked up from ``summaries`` itself; if the
      bound entry is absent (we cannot prove the bound conversation is staler), we
      do NOT rotate — returning ``None`` keeps the reader on its current binding
      rather than chasing a sibling on incomplete information.

    Deterministic on ties: a sibling whose activity merely EQUALS the bound
    cascade's (not strictly newer) is not a rotation, so a steady state never
    flaps. Selection of the newest among multiple siblings is by ``>`` so the
    single most-recent wins.

    :param summaries: The ``trajectorySummaries`` map from
        :func:`~omnigent.harnesses.antigravity_native.rpc.get_all_cascade_trajectories`
        (keyed by root conversation id).
    :param bound_cascade_id: The conversation id this reader is currently bound to.
    :returns: The newer-active root cascade's id when a rotation is warranted,
        else ``None``.
    """
    bound_summary = summaries.get(bound_cascade_id)
    if not isinstance(bound_summary, dict):
        # The bound conversation is not in the summary map — we cannot prove it is
        # staler than any sibling, so we must not rotate blindly. Stay bound.
        return None
    bound_activity = _summary_activity(bound_summary)

    best_id: str | None = None
    best_activity: datetime | None = None
    for cascade_id, summary in summaries.items():
        if not isinstance(summary, dict) or not _is_root_cascade(cascade_id, summary):
            continue  # never rotate to a non-cascade trajectory or a subagent child
        if cascade_id == bound_cascade_id:
            continue
        activity = _summary_activity(summary)
        if activity is None:
            continue  # a never-used (e.g. bare /clear-minted) cascade is not current
        if best_activity is None or activity > best_activity:
            best_id, best_activity = cascade_id, activity

    if best_id is None or best_activity is None:
        return None
    # Rotate only when the most-recent sibling is STRICTLY newer than the bound
    # cascade's own activity. A bound cascade that itself has no parseable activity
    # (bound_activity is None) is treated as the oldest, so any active sibling wins
    # — this is the /clear-before-first-turn case: a freshly-bound cascade that
    # never took a turn, then a sibling the user actually used, MUST rotate (else
    # the reader stays on the dead pre-/clear cascade). Siblings with no activity
    # are already excluded above, so this only fires for a genuinely-active sibling.
    if bound_activity is None or best_activity > bound_activity:
        return best_id
    return None


def _typed_root_cascade(summaries: dict[str, object]) -> str | None:
    """
    Return the most recently typed-into root cascade id, or ``None``.

    Root filters match rotation; requiring ``lastUserInputTime`` excludes the
    headless cold-start phantom and bare ``/clear`` mints (never typed into).
    Only UUID-shaped ids qualify: the id is later used as a file name and a
    ``--conversation`` argument, so a malformed key from the RPC is never adopted.

    :param summaries: ``trajectorySummaries`` from ``GetAllCascadeTrajectories``.
    :returns: The typed-into root cascade id, or ``None`` when none exists yet.
    """
    best_id: str | None = None
    best_input: datetime | None = None
    for cascade_id, summary in summaries.items():
        if not isinstance(summary, dict) or not _is_cascade_uuid(cascade_id):
            continue
        if not _is_root_cascade(cascade_id, summary):
            continue
        typed = _parse_activity_timestamp(summary.get("lastUserInputTime"))
        if typed is None:
            continue
        if best_input is None or typed > best_input:
            best_id, best_input = cascade_id, typed
    return best_id


def _running_root_cascade_id(summaries: dict[str, object]) -> str | None:
    """Return the most recently active root cascade agy currently reports running."""
    selected_id: str | None = None
    selected_activity: datetime | None = None
    for cascade_id, summary in summaries.items():
        if not cascade_id.strip() or not isinstance(summary, dict):
            continue
        if not _is_root_cascade(cascade_id, summary):
            continue
        if summary.get("status") != _CASCADE_RUN_STATUS_RUNNING:
            continue
        activity = _summary_activity(summary)
        if selected_id is None or (
            activity is not None and (selected_activity is None or activity > selected_activity)
        ):
            selected_id, selected_activity = cascade_id, activity
    return selected_id


def _is_cascade_uuid(cascade_id: str) -> bool:
    """Return whether *cascade_id* parses as a UUID (agy mints UUIDs for cascades)."""
    try:
        uuid.UUID(cascade_id)
    except ValueError:
        return False
    return True


async def _sleep(seconds: float) -> None:
    """
    Stubbable indirection for the poll/backoff sleep.

    Exists so tests can drive the loop without real delays without patching
    ``asyncio.sleep`` through the imported module singleton.

    :param seconds: Delay in seconds.
    :returns: None after the sleep completes.
    """
    await asyncio.sleep(seconds)


def _interaction_key(pending: PendingInteraction) -> _StepKey:
    """
    Return the :func:`_step_key` of the WAITING step *pending* was read from.

    :param pending: An interaction from :func:`pending_interaction`.
    :returns: That step's ``(trajectory_id, step_index, None)`` identity.
    """
    return (pending["trajectory_id"], pending["step_index"], None)


def _step_key(step: dict[str, object]) -> _StepKey:
    """
    Build the within-run dedup key for one RPC step.

    Reuses the mapper's ``trajectory_id`` + ``step_index`` extraction so the key
    is identical to the identity :func:`pending_interaction` keys on — a step is
    "the same step" for de-dup, status, and interaction purposes consistently.

    :param step: One step dict from ``GetCascadeTrajectorySteps``.
    :returns: A ``(trajectory_id, step_index, discriminator)`` identity tuple.
        The first two elements may be ``None``; the third is ``None`` for any
        step that has a ``step_index`` (its ``(trajectory_id, step_index)``
        pair is already unique) and a per-turn-unique discriminator only for a
        step that lacks one.
    """
    idx = _step_index(step)
    # A step WITH a step_index keeps its (trajectory_id, step_index) identity
    # (discriminator None) — unchanged dedup. A step withOUT one (USER_INPUT)
    # would otherwise collide on (trajectory_id, None) across every turn and be
    # silently de-duped after turn 1, dropping per-turn status + model-change;
    # fold a per-turn-unique discriminator so each turn keys distinctly.
    discriminator = None if idx is not None else _execution_discriminator(step)
    return (_trajectory_id(step), idx, discriminator)


def _is_user_turn_step(step: dict[str, object]) -> bool:
    """
    Return whether a step opens a turn (a USER_INPUT step).

    The RPC equivalent of the transcript forwarder's
    :func:`_is_turn_boundary_running`: a user input step starts a turn (agy then
    runs the model + tools).

    :param step: One RPC step dict.
    :returns: ``True`` for a ``CORTEX_STEP_TYPE_USER_INPUT`` step.
    """
    return step.get("type") == _TYPE_USER_INPUT


def _is_goal_input(step: dict[str, object]) -> bool:
    user_input = step.get("userInput")
    items = user_input.get("items") if isinstance(user_input, dict) else None
    if not isinstance(items, list):
        return False
    for entry in items:
        item = entry.get("item") if isinstance(entry, dict) else None
        command = item.get("slashCommand") if isinstance(item, dict) else None
        info = command.get("info") if isinstance(command, dict) else None
        if isinstance(info, dict) and info.get("name") == "goal":
            return True
    return False


def _is_assistant_text_close_step(step: dict[str, object]) -> bool:
    """
    Return whether a step closes a turn (assistant text, no further tool calls).

    The RPC equivalent of the transcript forwarder's
    :func:`_is_assistant_text_step`: a PLANNER_RESPONSE that carries assistant
    text (``modifiedResponse`` or ``response``) is the closing edge of a turn —
    agy answered and stopped. A planner step that only invokes a tool does not
    close the turn (the tool result, and possibly more planner steps, follow).

    The TEXT is what separates the two: a dispatching planner carries none, in
    either RPC shape. The ``toolCalls`` test below is a poll-shape-only
    belt-and-braces guard for a planner that somehow carried both — it cannot
    fire on the stream, where the field is stripped (see
    :func:`_is_turn_close_step`).

    :param step: One RPC step dict.
    :returns: ``True`` when the step is a DONE PLANNER_RESPONSE with non-empty
        text and an empty/absent ``toolCalls`` list.
    """
    # The turn-close edge must fire only on the DONE closing step. A GENERATING
    # planner frame already carries growing ``modifiedResponse`` text with no
    # ``toolCalls`` yet, so without this gate ``_emit_step`` would fire the IDLE
    # status edge mid-response (the spinner closes early) on the stream path.
    if step.get("status") != _STATUS_DONE:
        return False
    if step.get("type") != _TYPE_PLANNER_RESPONSE:
        return False
    planner = step.get("plannerResponse")
    if not isinstance(planner, dict):
        return False
    modified = planner.get("modifiedResponse")
    response = planner.get("response")
    text = modified if isinstance(modified, str) and modified else response
    if not isinstance(text, str) or not text.strip():
        return False
    tool_calls = planner.get("toolCalls")
    return not (isinstance(tool_calls, list) and tool_calls)


def _is_turn_close_step(step: dict[str, object], *, close_on_reply: bool = True) -> bool:
    """
    Return whether a step ends the current turn (fire the IDLE edge).

    A turn opens on USER_INPUT and stays open until agy stops working. Exactly
    two steps close it:

    * a DONE PLANNER_RESPONSE carrying assistant text
      (:func:`_is_assistant_text_close_step`) — agy answered and stopped; and
    * a terminal-ERROR PLANNER_RESPONSE — agy's model step failed, so no tool
      result or recovery planner follows.

    **Assistant text is the close signal, not the absence of ``toolCalls``.**
    Text is the one discriminator that holds in BOTH RPC shapes: a planner that
    dispatches a tool carries no text on the poll shape *or* the stream shape,
    while an answering planner carries text on both. ``toolCalls`` exists only
    on the poll shape (the stream strips it, as does ``metadata.toolCall``), so
    a "closes unless it dispatched" rule read a STREAMED dispatch — DONE, no
    toolCalls, no text — as a degenerate close and fired IDLE the moment agy
    called a tool, clearing the spinner for the rest of the turn.

    A DONE planner with neither text nor a dispatch is therefore NOT treated as
    a close: that shape is indistinguishable from a streamed dispatch, and
    guessing wrong strands every streamed tool turn. The genuinely degenerate
    turn is reconciled by the idle backstop (``_close_turn_if_stranded``), which
    closes on agy's own cascade status one detector interval later.

    Non-planner steps never close a turn here (a tool result is followed by a
    recovery/answer planner; closing on it would pre-empt that planner).

    :param step: One RPC step dict.
    :param close_on_reply: Whether a text reply can close this reader's turn.
    :returns: ``True`` when this step ends the turn.
    """
    if close_on_reply and _is_assistant_text_close_step(step):
        return True
    if step.get("type") != _TYPE_PLANNER_RESPONSE:
        return False
    return step.get("status") == _STATUS_ERROR


def _status_event(status: str, *, cancelled: bool = False) -> OutboundEvent:
    """
    Build an ``external_session_status`` edge.

    ``step_index`` is unused by the RPC read path (there is no durable per-step
    cursor to advance — that was retired with the transcript forwarder), so it is
    stamped 0; the field is retained only because :class:`OutboundEvent` is shared
    with the transcript path.

    :param status: Session status, e.g. ``"running"`` or ``"idle"``.
    :returns: One ``external_session_status`` event.
    """
    return OutboundEvent(
        event_type="external_session_status",
        data={"status": status, **({"turn_outcome": "cancelled"} if cancelled else {})},
        step_index=0,
    )


async def _post_event(
    client: httpx.AsyncClient,
    session_id: str,
    event: OutboundEvent,
) -> httpx.Response | None:
    """
    POST one mapped event with the shared bounded-retry delivery loop.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param event: The mapped event to deliver.
    :returns: The final HTTP response, or ``None`` on transport failure.
    """
    url = f"/v1/sessions/{url_component(session_id)}/events"
    payload: dict[str, object] = {"type": event.event_type, "data": event.data}
    return await post_session_event_with_retry(
        client=client,
        url=url,
        payload=payload,
        event_type=event.event_type,
        max_attempts=_POST_MAX_ATTEMPTS,
        retry_status_codes=_POST_RETRY_STATUS_CODES,
        sleep=_sleep,
        retry_delay=lambda attempt: _POST_RETRY_DELAY_SECONDS * attempt,
        logger_name=__name__,
    )


def _resolve_cascade_id(
    bridge_dir: Path,
    *,
    summaries_out: list[dict[str, object]] | None = None,
    skip_cascade_ids: frozenset[str] = frozenset(),
) -> str | None:
    """
    Return agy's current root cascade id, or ``None`` while state is a placeholder.

    A running root a prior rotation failed on is not selected: the reader keeps the
    persisted binding rather than mirroring that root into the old session.
    """
    state = read_bridge_state(bridge_dir)
    if state is None or is_placeholder_conversation_id(state.conversation_id):
        return None
    port = _resolve_rpc_port(state.conversation_id)
    if port is None:
        return state.conversation_id
    try:
        body = get_all_cascade_trajectories(port)
    except (httpx.HTTPError, ValueError):
        return state.conversation_id
    summaries = body.get("trajectorySummaries") if isinstance(body, dict) else None
    if not isinstance(summaries, dict):
        return state.conversation_id
    if summaries_out is not None:
        summaries_out.append(summaries)
    candidates = {
        cascade_id: summary
        for cascade_id, summary in summaries.items()
        if cascade_id not in skip_cascade_ids
    }
    return _running_root_cascade_id(candidates) or state.conversation_id


class _UnknownPersistedHistory(Exception):
    """The old root cannot yet be distinguished from an unused phantom."""


async def _running_root_divergence_seed(
    bridge_dir: Path,
    cascade_id: str,
    summaries: dict[str, object] | None,
    *,
    skip_cascade_ids: frozenset[str],
) -> int | None:
    """
    Return the adoption/rotation seed for a discovered cascade off bridge state, or ``None``.

    Discovery (:func:`_resolve_cascade_id`) binds agy's RUNNING root cascade, which
    after a reader (re)start can differ from the conversation persisted in bridge
    state: the TUI minted a fresh root (its first typed turn, or a ``/clear``) while
    the restart landed before the live adoption/rotation ran. Binding that root
    directly would mirror its events into the stale session and leave bridge state
    and the session's ``external_session_id`` pointing at the old conversation.

    A non-``None`` seed makes :func:`supervise_reader` report the divergence like a
    rotation, so :func:`run_reader_with_bridge` runs the SAME adoption/rotation path
    it runs for a live ``/clear`` — adoption rewrites bridge state in place and
    records the external id; rotation forks a replacement session. The seed carries
    the same distinction that loop derives from the bound cascade's committed turns:
    ``0`` when the persisted conversation was never typed into (the cold-start
    ``StartCascade`` phantom → adopt in place) and ``1`` when it had user input (a
    genuine ``/clear`` → fork). Unknown history must be retried, not adopted.

    :param bridge_dir: Native Antigravity bridge directory.
    :param cascade_id: The cascade id discovery bound (the running root).
    :param summaries: The trajectory summaries read during discovery.
    :param skip_cascade_ids: Cascade ids a prior rotation attempt failed on; the
        reader keeps serving those bindings instead of re-signalling them.
    :returns: ``0`` or ``1`` when discovery diverged from bridge state, else ``None``.
    :raises _UnknownPersistedHistory: When the old root cannot be classified.
    """
    if cascade_id in skip_cascade_ids:
        return None
    state = await asyncio.to_thread(read_bridge_state, bridge_dir)
    if state is None or is_placeholder_conversation_id(state.conversation_id):
        return None
    if state.conversation_id == cascade_id:
        return None
    persisted = summaries.get(state.conversation_id) if summaries is not None else None
    if (
        not isinstance(persisted, dict)
        or not _is_root_cascade(state.conversation_id, persisted)
        or persisted.get("status") not in (_CASCADE_RUN_STATUS_IDLE, _CASCADE_RUN_STATUS_RUNNING)
        or (
            "trajectoryMetadata" in persisted
            and not isinstance(persisted["trajectoryMetadata"], dict)
        )
    ):
        raise _UnknownPersistedHistory
    if "lastUserInputTime" not in persisted:
        return 0
    if _parse_activity_timestamp(persisted["lastUserInputTime"]) is None:
        raise _UnknownPersistedHistory
    return 1


def _resolve_rpc_port(cascade_id: str) -> int | None:
    """
    Return the agy connect-RPC port that hosts ``cascade_id``, or ``None``.

    Mirrors :func:`omnigent.harnesses.antigravity_native.rpc.resolve_language_server_port`'s
    port-first discipline: enumerate every live agy connect-RPC port and bind the
    one whose ``GetConversationMetadata`` confirms it hosts this cascade id. A
    recycled/foreign port (a different live agy) is rejected because it cannot
    echo this id.

    :param cascade_id: agy cascade id (equal to the conversation id) to locate.
    :returns: A validated connect-RPC port hosting ``cascade_id``, or ``None``
        when no running agy could be matched yet.
    """
    for port in _candidate_agy_rpc_ports():
        if _conversation_matches(port, cascade_id):
            return port
    return None


@dataclass
class _RecoveryScanLog:
    """Per-discovery throttling for recovery-scan warnings that would repeat every round."""

    port_log: ColdStartPortLog = field(default_factory=ColdStartPortLog)
    foreign_misses: dict[str, int] = field(default_factory=dict)


def _recover_placeholder_cascade(
    bridge_dir: Path, *, scan_log: _RecoveryScanLog | None = None
) -> str | None:
    """
    Adopt agy's TUI-minted cascade while bridge state still holds the placeholder.

    Nothing else replaces a stale placeholder: discovery rejects it and the
    rotation detector starts only after discovery binds. Safety mirrors the
    cold-start — pane-scoped port (no local pane, no scan), typed-into root
    cascades only, and the cascade's conversation db must exist under this
    session's own Gemini dir (a foreign agy writes to its own).

    :param bridge_dir: Native Antigravity bridge directory.
    :param scan_log: Throttling state shared by one discovery run: the resolver's
        restricted-``/proc`` fallback is reported at WARNING once, and a cascade
        missing from this session's Gemini dir at WARNING on its second miss (the
        first is usually agy's write lag), DEBUG otherwise. A fresh log when ``None``.
    :returns: The adopted cascade id (persisted), or ``None`` this round.
    """
    log = scan_log if scan_log is not None else _RecoveryScanLog()
    state = read_bridge_state(bridge_dir)
    if state is None or not is_placeholder_conversation_id(state.conversation_id):
        return None
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path = Path(info["socket_path"])
    if not socket_path.exists():
        # A socket that is not on this host cannot scope the scan (and its pane
        # cannot have delivered a web turn from here); skip this round.
        return None
    port = resolve_cold_start_agy_rpc_port(socket_path, info["tmux_target"], log=log.port_log)
    if port is None:
        return None
    try:
        body = get_all_cascade_trajectories(port)
    except (httpx.HTTPError, ValueError) as exc:
        _logger.debug(
            "agy placeholder recovery: GetAllCascadeTrajectories failed; retrying "
            "next round: port=%s error=%r",
            port,
            exc,
        )
        return None
    summaries = body.get("trajectorySummaries")
    if not isinstance(summaries, dict):
        return None
    cascade_id = _typed_root_cascade(summaries)
    if cascade_id is None:
        return None
    if not agy_conversation_db(bridge_dir, cascade_id).is_file():
        # agy writes the db shortly after listing the cascade, so the first miss is
        # usually that lag; a repeat miss means a foreign agy and is reported once.
        misses = log.foreign_misses.get(cascade_id, 0)
        _logger.log(
            logging.WARNING if misses == 1 else logging.DEBUG,
            "agy placeholder recovery: typed cascade %s on port %s is not (yet) in this "
            "session's Gemini dir (a foreign agy, or agy has not written it yet); "
            "refusing to adopt.",
            cascade_id,
            port,
        )
        log.foreign_misses[cascade_id] = misses + 1
        return None
    # The scan took seconds: a cold-start may have bound a real id, or a recreated
    # terminal reseeded the placeholder. Write only over the state this scan read.
    try:
        adopted = update_conversation_id(bridge_dir, cascade_id, expected_state=state)
    except OSError as exc:
        # A transient write failure must not end discovery; the next round retries.
        _logger.warning(
            "agy placeholder recovery: could not persist cascade %s; retrying next "
            "round: bridge_dir=%s error=%r",
            cascade_id,
            bridge_dir,
            exc,
        )
        return None
    if not adopted:
        return None
    _logger.info(
        "agy reader adopted the TUI-minted cascade past a stale placeholder "
        "(cold-start never bound a real id): bridge_dir=%s cascade=%s",
        bridge_dir,
        cascade_id,
    )
    return cascade_id


async def _discover(
    bridge_dir: Path,
    *,
    poll_interval_s: float,
    stop: StopPredicate,
    on_adopted: Callable[[str], Awaitable[None]] | None = None,
    summaries_out: list[dict[str, object]] | None = None,
    skip_cascade_ids: frozenset[str] = frozenset(),
) -> tuple[str, int] | None:
    """
    Resolve ``(cascade_id, port)``, polling until ready or asked to stop.

    Two stages, each "poll until ready, never guess": first the real cascade id
    from bridge state (past the launcher placeholder), then the connect-RPC port
    that confirms ownership of that cascade. Discovery work (file read + blocking
    httpx TLS probes) runs in a worker thread so the event loop stays responsive.

    While the placeholder persists, the loop retries the recovery scan
    (:func:`_recover_placeholder_cascade`) every
    :data:`_PLACEHOLDER_RECOVERY_INTERVAL_S` and awaits ``on_adopted`` as soon as
    an adoption is persisted, before the port resolves.

    Readiness is checked BEFORE ``stop`` each round, so a discovery that resolves
    immediately consumes none of the caller's poll budget — ``stop`` is a
    "give up while still waiting" valve (the runner owns restart), not a cost the
    happy path pays. Discovery therefore always attempts at least one resolution.

    :param bridge_dir: Native Antigravity bridge directory.
    :param poll_interval_s: Seconds to wait between discovery polls.
    :param stop: Predicate consulted only when a round did NOT resolve; when it
        returns ``True`` the discovery loop gives up (the runner owns restart).
    :param on_adopted: Awaited once with the cascade id the recovery scan adopted;
        the caller records it as the session's external id, since no
        rotation-based first adoption will run for it.
    :param summaries_out: Receives the trajectory summaries read for the bound root.
    :param skip_cascade_ids: Running roots a prior rotation failed on; discovery
        keeps the persisted binding instead of selecting them.
    :returns: ``(cascade_id, port)`` once both resolve, or ``None`` if ``stop``
        fired before discovery completed.
    """
    scan_log = _RecoveryScanLog()
    next_recovery_at = 0.0
    while True:
        summaries: list[dict[str, object]] = []
        cascade_id = await asyncio.to_thread(
            _resolve_cascade_id,
            bridge_dir,
            summaries_out=summaries,
            skip_cascade_ids=skip_cascade_ids,
        )
        if cascade_id is None and time.monotonic() >= next_recovery_at:
            next_recovery_at = time.monotonic() + _PLACEHOLDER_RECOVERY_INTERVAL_S
            cascade_id = await asyncio.to_thread(
                _recover_placeholder_cascade, bridge_dir, scan_log=scan_log
            )
            if cascade_id is not None and on_adopted is not None:
                await on_adopted(cascade_id)
        if cascade_id is not None:
            port = await asyncio.to_thread(_resolve_rpc_port, cascade_id)
            if port is not None:
                _logger.info(
                    "agy RPC reader bound: bridge_dir=%s cascade=%s port=%s",
                    bridge_dir,
                    cascade_id,
                    port,
                )
                if summaries_out is not None and summaries:
                    summaries_out.append(summaries[0])
                return cascade_id, port
        if stop():
            return None
        await _sleep(poll_interval_s)


async def _watch_for_rotation(
    *,
    port: int,
    bound_cascade_id: str,
    interval_s: float,
    skip_cascade_ids: frozenset[str],
    on_rotation: Callable[[str], None],
    on_quiescent: Callable[..., Awaitable[bool | None]] | None = None,
    goal_open: Callable[[], bool] | None = None,
) -> None:
    """
    Poll ``GetAllCascadeTrajectories`` for a ``/clear`` rotation, then signal once.

    The Task T-G rotation DETECTOR, run as a background task alongside the
    stream/poll reader body (which is bound to one cascade and so cannot itself
    observe a sibling conversation). Every ``interval_s`` it fetches the cascade
    summaries and asks :func:`_detect_rotated_cascade` whether a newer-active root
    cascade exists; the FIRST time one does, it invokes ``on_rotation`` with the
    new cascade id and returns (one rotation per detector — the caller tears the
    reader body down, rotates the session, and starts a fresh detector on rebind).

    ``skip_cascade_ids`` are cascades a PRIOR rotation attempt already failed to
    bind (e.g. the Omnigent session-create errored); ignoring them here is what
    prevents a hot re-detect/re-fail loop when rotation cannot complete — the
    reader then keeps serving the old binding without this detector flapping.

    Termination is by CANCELLATION only (``supervise_reader``'s ``finally`` always
    cancels this task): the detector deliberately does NOT consult the reader's
    ``stop`` predicate, so it never races the bounded body loop's shared
    iteration counter under test. Best-effort: a fetch failure
    (``httpx.HTTPError`` / ``ValueError``) is logged and skipped (the next tick
    retries) so a transient agy fault never kills the detector. A benign
    ``httpx.ConnectError`` (connection refused — the port is already gone during
    teardown/rotation/shutdown before this task is cancelled) is logged at DEBUG
    rather than WARNING to avoid spamming the log every tick; every other
    ``httpx.HTTPError`` (e.g. a hung-but-listening port raising ``ReadTimeout``)
    still WARNs because it signals a real fault.

    :param port: Validated connect-RPC port (the bound reader's port).
    :param bound_cascade_id: The cascade id the reader is currently bound to.
    :param interval_s: Seconds between rotation checks (kept coarse — a few seconds
        — so the loopback RPC is not hammered).
    :param skip_cascade_ids: Cascade ids a prior rotation attempt failed to bind;
        never re-signalled.
    :param on_rotation: Called once with the detected new cascade id.
    :param on_quiescent: Optional turn-close BACKSTOP, awaited once the bound
        cascade has reported idle on :data:`_QUIESCENT_TICKS_TO_CLOSE`
        consecutive ticks. Unlike ``on_rotation`` this does NOT end the detector:
        a session can go idle and busy again many times over its life. It exists
        so a turn the step-based close missed cannot strand the session forever —
        the cost of a miss becomes one interval, not a permanent hang. When it
        returns ``True`` (it deferred the close), it is awaited again with
        ``retry=True`` on each later idle tick until it stops deferring.
    :returns: None.
    """
    idle_ticks = 0
    retry_quiescent = False
    while True:
        await _sleep(interval_s)
        try:
            body = await asyncio.to_thread(get_all_cascade_trajectories, port)
        except httpx.ConnectError as exc:
            # Connection refused is benign here: the agy port is gone because the
            # terminal is being torn down / rotated / shut down before this
            # detector task is cancelled. No spawn or leak — the next tick retries
            # and the supervisor cancels us — so log at DEBUG to avoid spam.
            _logger.debug(
                "agy rotation detector: GetAllCascadeTrajectories connect refused "
                "(port likely gone during teardown); retrying: "
                "bound_cascade=%s port=%s error=%r",
                bound_cascade_id,
                port,
                exc,
            )
            continue
        except (httpx.HTTPError, ValueError) as exc:
            _logger.warning(
                "agy rotation detector: GetAllCascadeTrajectories failed; retrying: "
                "bound_cascade=%s port=%s error=%r",
                bound_cascade_id,
                port,
                exc,
            )
            continue
        summaries = body.get("trajectorySummaries")
        if not isinstance(summaries, dict):
            continue
        if on_quiescent is not None:
            if _cascade_is_idle(summaries, bound_cascade_id):
                idle_ticks += 1
                if idle_ticks == _QUIESCENT_TICKS_TO_CLOSE:
                    retry_quiescent = await on_quiescent() is True
                elif idle_ticks > _QUIESCENT_TICKS_TO_CLOSE and (
                    retry_quiescent or (goal_open is not None and goal_open())
                ):
                    retry_quiescent = await on_quiescent(retry=retry_quiescent) is True
            else:
                idle_ticks = 0
                retry_quiescent = False
        new_cascade_id = _detect_rotated_cascade(summaries, bound_cascade_id)
        if new_cascade_id is None or new_cascade_id in skip_cascade_ids:
            continue
        _logger.info(
            "agy rotation detector: bound conversation %s was rotated away (newer-active "
            "cascade %s, likely a TUI /clear); signalling rebind",
            bound_cascade_id,
            new_cascade_id,
        )
        on_rotation(new_cascade_id)
        return


async def supervise_reader(
    bridge_dir: Path,
    session_id: str,
    *,
    client: httpx.AsyncClient,
    on_pending_interaction: OnPendingInteraction,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    stop: StopPredicate | None = None,
    detect_rotation_interval_s: float = _DEFAULT_ROTATION_INTERVAL_S,
    skip_cascade_ids: frozenset[str] = frozenset(),
    committed_steps_out: list[int] | None = None,
    subagent_interactions: SubagentInteractions | None = None,
) -> str | None:
    """
    Poll agy's RPC for trajectory steps and mirror them into the Omnigent session.

    The read-path driver: it discovers the cascade id + connect-RPC port (polling
    until ready), then on each poll reads the full trajectory step snapshot, and
    for every step it has not seen before this run:

    * maps the step to conversation-item events (:func:`map_step_to_events`) and
      POSTs each one, including user turns, with a stable source identity;
    * emits an ``external_session_status`` RUNNING edge when a user turn opens and
      an IDLE edge when the turn finishes, each only on a real
      transition (deduped via an in-memory turn-active flag);
    * when the step is ``WAITING`` for user interaction, invokes
      ``on_pending_interaction`` exactly once for that interaction (the Task 8
      bridge drives the elicitation + answer).

    De-dup is by ``(trajectory_id, step_index)`` identity in an in-memory
    seen-set, so re-reading the same snapshot posts nothing within a run. Across
    restarts, the server deduplicates items by their stable source ids.
    Tool-call ids are derived from each step's own
    ``(trajectory, step)`` identity by the mapper, so a re-read or a fallback to
    a different RPC re-derives the same id rather than re-keying the pair.

    Error handling: an RPC failure on a poll — ``httpx.HTTPError`` (transport AND
    non-2xx both raise it) or a ``ValueError`` (a non-JSON 200 body) — is logged
    and swallowed so a transient fault never kills the loop; the next poll
    recovers.

    Task T-G ``/clear`` rotation: the stream/poll reader body runs as a CANCELLABLE
    task and, ALONGSIDE it, a :func:`_watch_for_rotation` background task polls
    ``GetAllCascadeTrajectories`` every ``detect_rotation_interval_s`` (the stream
    is bound to one cascade and cannot see a sibling). When it detects a
    newer-active root cascade (a TUI ``/clear`` mints one) it records the new id and
    CANCELS the body task — necessary because after a ``/clear`` the bound cascade
    goes idle and the stream blocks inside a deadline-less ``aiter_bytes`` read,
    where the cooperative ``stop`` checkpoint is never reached; cancellation
    interrupts that wedged read. This function then RETURNS the new cascade id so
    :func:`run_reader_with_bridge` can rotate the Omnigent session and rebind. When
    the body ends on its own (the ``stop`` predicate fired, or the stream+poll both
    exited) it returns ``None``; an EXTERNAL cancellation of this coroutine (no
    rotation recorded) propagates rather than being mistaken for a rotation.

    :param bridge_dir: Native Antigravity bridge directory (identifies the
        session whose agy conversation to mirror).
    :param session_id: Omnigent conversation id to mirror into, e.g.
        ``"conv_abc123"``.
    :param client: HTTP client for Omnigent event posts.
    :param on_pending_interaction: Async callback handed each distinct WAITING
        interaction (the Task 8 interaction bridge), as
        ``(cascade_id, port, pending)`` — the SAME cascade id + connect-RPC port
        the reader discovered, so the bridge targets agy's live conversation
        without re-discovering. Invoked at most once per
        ``(trajectory_id, step_index)``.
    :param poll_interval_s: Seconds between RPC polls (and discovery polls).
    :param stop: Optional predicate consulted once per loop iteration; when it
        returns ``True`` the loop exits. ``None`` (production) loops until the
        task is cancelled. Provided so tests drive a bounded number of
        iterations.
    :param detect_rotation_interval_s: Seconds between ``/clear``-rotation checks
        (kept coarse so the loopback RPC is not hammered).
    :param skip_cascade_ids: Cascade ids a prior rotation attempt failed to bind;
        the rotation detector never re-signals them (prevents a hot
        detect/rotate-fail loop — the reader keeps the old binding instead).
    :param subagent_interactions: Builds the interaction handler for each
        mirrored sub-agent; ``None`` leaves their WAITING steps unanswered.
    :returns: The detected new cascade id when a ``/clear`` rotation was observed,
        or when discovery bound a running root that bridge state does not name
        (the caller reconciles both through adoption/rotation + rebind), or
        ``None`` when the reader body ended on its own (``stop`` fired / both
        paths exited).
    """
    should_stop: StopPredicate = stop if stop is not None else (lambda: False)

    async def _record_adopted(adopted_cascade_id: str) -> None:
        # Placeholder recovery binds the TUI-minted conversation directly, so no
        # rotation-based first adoption will record it for --resume.
        await _record_external_session_id(client, session_id, adopted_cascade_id)

    while True:
        summaries: list[dict[str, object]] = []
        discovered = await _discover(
            bridge_dir,
            poll_interval_s=poll_interval_s,
            stop=should_stop,
            on_adopted=_record_adopted,
            summaries_out=summaries,
            skip_cascade_ids=skip_cascade_ids,
        )
        if discovered is None:
            return None
        cascade_id, port = discovered
        try:
            divergence_seed = await _running_root_divergence_seed(
                bridge_dir,
                cascade_id,
                summaries[0] if summaries else None,
                skip_cascade_ids=skip_cascade_ids,
            )
            break
        except _UnknownPersistedHistory:
            _logger.warning("agy reader cannot reconcile unknown persisted root history; retrying")
            if should_stop():
                return None
            await _sleep(poll_interval_s)
    if divergence_seed is not None:
        # Discovery bound a running root that bridge state does not name. Do not
        # start the body on it: report it like a rotation so the caller runs the
        # adoption/rotation path (bridge state, external id and destination
        # session all move to the new cascade) before anything mirrors into the
        # stale binding. The interrupt still targets the running cascade — after
        # the reconcile, the rebound run discovers it from the updated state.
        _logger.info(
            "agy reader discovered running root %s diverging from bridge state; "
            "reconciling through the adoption/rotation path",
            cascade_id,
        )
        if committed_steps_out is not None and not committed_steps_out:
            committed_steps_out.append(divergence_seed)
        return cascade_id

    # One set of cross-poll/cross-frame trackers per reader run, shared by BOTH
    # the stream path and the poll fallback so a fall-through after a partial
    # stream does not re-post already-mirrored steps or re-open turns.
    def _record_turn_completion(completed_cascade_id: str, user_input_at: str) -> None:
        record_completed_agy_turn(
            bridge_dir,
            cascade_id=completed_cascade_id,
            last_user_input_time=user_input_at,
        )

    state = _ReaderState(
        seen=set(),
        interacted=set(),
        port=port,
        subagent_interactions=subagent_interactions,
        active_turn_cascade_id=cascade_id,
        turn_completion_recorder=_record_turn_completion,
        bridge_dir=bridge_dir,
    )

    # Task T-G: the rotation detector records the new cascade id here and the
    # ``stop`` predicate the reader body consults flips to True so the body exits
    # cleanly at its next checkpoint (between stream re-entries / poll iterations).
    # That checkpoint, however, is never reached while the stream is wedged on a
    # deadline-less idle read (after a ``/clear`` the bound cascade goes IDLE and
    # ``aiter_bytes`` blocks with no frame and no trailer), so the detector ALSO
    # cancels the body task below — cancellation interrupts the wedged read where a
    # cooperative ``stop`` re-check cannot. One-shot per supervise_reader run; the
    # caller rebinds with a fresh detector.
    rotation_holder: list[str] = []
    polling = False

    # The reader body runs as a cancellable task (created below) so a detected
    # rotation can interrupt a stream blocked inside ``aiter_bytes`` — a plain
    # ``await`` of the body would never return, since neither ``_stream_loop``'s
    # outer ``while`` nor its post-``async for`` ``stop`` checkpoint is reached
    # while the read is wedged. ``_on_rotation`` references the task through this
    # holder so it is safe even though the task is created AFTER the detector's
    # callback is defined (the detector cannot fire before its task is scheduled
    # and runs its first ``await``, by which point ``body_holder`` is populated).
    body_holder: list[asyncio.Task[None]] = []

    def _on_rotation(new_cascade_id: str) -> None:
        if not rotation_holder:
            rotation_holder.append(new_cascade_id)
            # Interrupt a stream wedged on a deadline-less idle read; a cooperative
            # ``_body_should_stop`` re-check would never run while it blocks.
            if body_holder:
                body_holder[0].cancel()

    # The open turn a backstop pass deferred closing, so a retry closes only that turn.
    deferred_turn: list[tuple[str, str | None]] = []

    def _open_turn() -> tuple[str, str | None] | None:
        if not state.turn_active:
            return None
        return (state.active_turn_cascade_id or cascade_id, state.active_turn_input_at)

    async def _close_turn_if_stranded(*, retry: bool = False) -> bool:
        # Turn-close BACKSTOP. The step-based close (``_is_turn_close_step``) is the
        # fast path; this fires only when agy itself has reported the cascade idle
        # and Omnigent still believes a turn is open — i.e. the close was missed.
        # Reconciliation rather than edge detection, so a missed/unknown/reordered
        # step costs one detector interval instead of stranding the session.
        # Returns True when it deferred, so the detector asks again next idle tick.
        deferred = deferred_turn.pop() if deferred_turn else None
        turn = _open_turn()
        if turn is None or (retry and turn != deferred):
            # A newer turn has not itself been idle for the close threshold.
            return False
        if state.goal_turn is not None:
            async with state.steps_lock:
                if polling or _open_turn() != turn or state.goal_turn is None:
                    return False
                try:
                    await _drain_idle_goal(
                        port=port,
                        cascade_id=cascade_id,
                        client=client,
                        session_id=session_id,
                        state=state,
                        on_pending_interaction=on_pending_interaction,
                    )
                except (
                    httpx.HTTPError,
                    ValueError,
                    AntigravityRpcError,
                    _GoalDeliveryError,
                ) as exc:
                    _logger.warning("agy goal reconciliation failed; retrying: %r", exc)
                if state.turn_active and state.goal_turn is not None:
                    deferred_turn.append(_open_turn() or turn)
                    return True
            return False
        if state.interrupt_resolution_in_progress:
            deferred_turn.append(turn)
            return True
        completion_cascade_id, user_input_at = turn
        pending = await asyncio.to_thread(read_pending_agy_interrupt, bridge_dir)
        if pending is not None and pending[:2] == turn:
            expires = _parse_activity_timestamp(pending[3])
            if expires is not None and datetime.now(UTC) < expires:
                if _open_turn() != turn:
                    return False
                deferred_turn.append(turn)
                return True
        confirmed = await asyncio.to_thread(read_confirmed_agy_interrupt, bridge_dir)
        # The body runs during those reads: it may have opened a newer turn.
        if _open_turn() != turn:
            return False
        if state.interrupt_resolution_in_progress:
            deferred_turn.append(turn)
            return True
        cancelled = state.cancelled_tool_for_turn or (
            not state.planner_seen_for_turn
            and confirmed is not None
            and confirmed[:2] == (completion_cascade_id, user_input_at)
        )
        # Finish the old turn's cleanup before awaiting the post: the body may open
        # a newer turn meanwhile, and its state must survive.
        state.turn_active = False
        state.active_turn_cascade_id = None
        state.active_turn_input_at = None
        state.planner_seen_for_turn = False
        state.cancelled_tool_for_turn = False
        _logger.info(
            "agy reader closing a turn agy reports finished but Omnigent still had "
            "open (step-based close was missed): session=%s cascade=%s",
            session_id,
            cascade_id,
        )
        # Idle alone does not establish whether the terminal planner failed, so the
        # backstop records no completion; the idle marker still says whether it was cancelled.
        await _post_event(client, session_id, _status_event(_STATUS_IDLE, cancelled=cancelled))
        return False

    def _body_should_stop() -> bool:
        # The reader body stops either on the caller's stop OR once a rotation was
        # detected (so it does not keep mirroring the now-dead conversation). This
        # covers the cooperative exits (between stream re-entries / poll iterations);
        # a stream blocked mid-read is interrupted by ``_on_rotation``'s cancel.
        return should_stop() or bool(rotation_holder)

    async def _run_body() -> None:
        nonlocal polling
        # STREAM-primary (Task T-D): consume the connect server-stream for live
        # ``output_text_delta`` typing parity. On a stream error (transport
        # ``httpx.HTTPError`` or a connect-trailer ``AntigravityRpcError``) fall
        # back to the committed-only poll loop — graceful degradation to Phase-1
        # behaviour — rather than letting the error kill the reader. The shared
        # ``state`` makes the fallback idempotent against whatever the stream
        # already delivered. Both paths consult ``_body_should_stop`` so a detected
        # rotation ends them cooperatively; a rotation that lands while the stream
        # is blocked instead cancels this task.
        try:
            await _stream_loop(
                port=port,
                cascade_id=cascade_id,
                client=client,
                session_id=session_id,
                on_pending_interaction=on_pending_interaction,
                state=state,
                stop=_body_should_stop,
            )
        except (httpx.HTTPError, ValueError, AntigravityRpcError, _GoalDeliveryError) as exc:
            async with state.steps_lock:
                polling = True
            _logger.warning(
                "agy RPC reader stream failed; falling back to poll (committed-only, "
                "no live deltas): cascade=%s port=%s error=%r",
                cascade_id,
                port,
                exc,
            )
            await _poll_loop(
                port=port,
                cascade_id=cascade_id,
                client=client,
                session_id=session_id,
                on_pending_interaction=on_pending_interaction,
                state=state,
                poll_interval_s=poll_interval_s,
                stop=_body_should_stop,
            )

    body_task = asyncio.create_task(_run_body(), name="antigravity-reader-body")
    body_holder.append(body_task)

    # Started AFTER ``body_task`` exists so ``_on_rotation`` can never fire before
    # the task is available to cancel (the holder is already populated).
    rotation_task = asyncio.create_task(
        _watch_for_rotation(
            port=port,
            bound_cascade_id=cascade_id,
            interval_s=detect_rotation_interval_s,
            skip_cascade_ids=skip_cascade_ids,
            on_rotation=_on_rotation,
            on_quiescent=_close_turn_if_stranded,
            goal_open=lambda: not polling and state.turn_active and state.goal_turn is not None,
        ),
        name="antigravity-rotation-detector",
    )

    try:
        await body_task
    except asyncio.CancelledError:
        # A rotation cancels the body on purpose (``_on_rotation`` set
        # ``rotation_holder`` before cancelling), so fall through to return the new
        # cascade id. An EXTERNAL cancellation of ``supervise_reader`` (shutdown)
        # arrives with NO rotation recorded — re-raise so it propagates rather than
        # being swallowed as a phantom rotation.
        if not rotation_holder:
            raise
    finally:
        # Stop the rotation detector (it may still be sleeping between ticks) and
        # the off-loop interaction bridge before returning, so a cancelled/stopped
        # reader leaks neither task. Order: detector first (it owns no human-facing
        # state), then the interaction task (may be awaiting a day-long verdict).
        rotation_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await rotation_task
        # Ensure the body task is finalized on EVERY exit path (notably an external
        # cancel, where ``await body_task`` re-raised above before it could be
        # awaited to completion) so no task leaks. A rotation/normal exit leaves it
        # already done, making this a no-op.
        if not body_task.done():
            body_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await body_task
        # Sub-agent mirrors are drained too: a teardown mid-flight must not leave
        # them polling a cascade whose agy is going away.
        await _drain_reader_tasks(state)

    # Report how many committed steps (turns) this run mirrored for the bound
    # cascade. The caller uses a count of 0 to distinguish "first TUI-minted
    # cascade adoption" (the cold-start StartCascade phantom never took a turn)
    # from a genuine ``/clear`` (the bound cascade HAD turns) — see
    # :func:`run_reader_with_bridge`. A running-root divergence returns before the
    # body starts with the same 0/1 distinction already seeded, so the caller
    # reconciles it through the same path.
    if committed_steps_out is not None and not committed_steps_out:
        committed_steps_out.append(len(state.seen))
    return rotation_holder[0] if rotation_holder else None


@dataclass
class _ReaderState:
    """
    Per-run trackers shared across the stream loop and the poll fallback.

    Kept in one object so a fall-through from a partially consumed stream to the
    poll loop reuses the same de-dup/turn/interaction state — a step already
    mirrored over the stream is not re-posted by the poll loop, and an open turn
    is not re-opened.

    :param seen: :func:`_step_key` identities whose COMMITTED items have been
        posted, so the on-connect snapshot replay (and steady-state re-reads)
        post nothing.
    :param interacted: Identities whose WAITING interaction was already handed to
        the bridge, so a re-sent WAITING frame does not re-fire it.
    :param prefixes: Per-PLANNER ``step_index`` → the ``modifiedResponse`` text
        actually SENT as deltas so far, so each frame emits only the NEW suffix.
        Advanced only when a delta goes out: it mirrors the server's buffer, and
        anchoring it to text that was never sent would cut the next delta from
        the wrong offset. Cleared for a step when its committed ``message`` is
        posted (stream path only; the poll path never populates it).
    :param delta_chunks: Per-PLANNER ``step_index`` → how many text deltas have
        been emitted for it, which is the delta ``index`` the server orders on.
        A counter rather than the forwarded byte offset because agy can replace
        a partial with a SHORTER post-moderation rewrite: the offset would then
        move backwards and the server would drop the closing ``final`` chunk,
        leaving the message in flight to be replayed. Cleared with ``prefixes``.
    :param reasoning_prefixes: Per-PLANNER ``step_index`` → the ``thinking`` text
        already forwarded as reasoning deltas, mirroring ``prefixes`` for the
        reasoning stream (design §10.2). A step's first entry doubles as the
        "reasoning started" marker: absent ⇒ the next reasoning delta is the
        step's first (carries ``started=True``). Cleared with ``prefixes`` when the
        committed ``message`` is posted (stream path only).
    :param turn_active: Whether a turn is currently considered open (a RUNNING
        edge fired and no closing IDLE edge yet).
    :param posted_model_enum: The last model enum already mirrored via
        ``external_model_change``. ``None`` = none posted yet.  Tracks the raw
        enum (NOT the displayName) so de-dup comparison is enum-stable.
    :param model_catalog: Cached result of ``GetAvailableModels`` for this
        reader run (fetched once on first model-change detection; ``None``
        until needed).
    :param port: Validated connect-RPC port used for lazy catalog fetch.
    :param cumulative_input_tokens: Running session total of input tokens
        accumulated across all PLANNER_RESPONSE DONE steps this run. The server
        treats ``external_session_usage.cumulative_input_tokens`` as a SET
        (new value = current total), so we must sum, not emit per-call values.
        Reset to 0 at the start of each reader run; a T-G /clear rotation rebinds
        with a FRESH ``_ReaderState`` (``supervise_reader`` is re-entered), so the
        new conversation's cost badge starts from 0 automatically.
    :param cumulative_output_tokens: Running session total of output tokens.
    :param cumulative_cache_read_input_tokens: Running session total of
        cache-read input tokens.
    :param interaction_task: The single in-flight interaction-bridge task, or
        ``None`` when none is running. The bridge runs OFF the reader loop so
        streaming/mirroring continues while a human answers (a long-poll can last
        a day); at most one runs at a time because the in-flight bridge owns agy's
        WAITING-timeout retries (a second would double-fire). Cancelled on reader
        teardown.
    :param surfaced_elicitations: ``_StepKey`` → the deterministic elicitation id
        published for that WAITING step. Populated when an interaction is handed to
        the bridge; consumed by :func:`_maybe_withdraw_interaction` when the step
        is later seen NO LONGER WAITING (answered in the agy TUI, or agy timed
        out) to WITHDRAW the still-parked web card (#1200, direction 2). An entry
        is removed once withdrawn so the withdraw posts at most once.
    :param interaction_rescans: In-flight re-scan tasks scheduled by a bridge's
        done-callback to surface a WAITING gate deferred while the bridge ran.
        Held as strong refs so they are not GC'd mid-run; cancelled on teardown.
    :param subagent_mirrors: agy child cascade id → the task mirroring that
        cascade into its own Omnigent child session. One per sub-agent, started
        when the parent's ``INVOKE_SUBAGENT`` step first names the child and
        held as a strong ref so it is not GC'd mid-run; cancelled on teardown.
        Doubles as the start-once guard — a re-sent step re-enters the handler
        every frame while the sub-agents work.
    :param subagent_interactions: Builds the interaction handler for each
        sub-agent this run mirrors (inherited by nested ones), or ``None`` to
        leave sub-agent interactions unanswered.
    :param active_turn_cascade_id: Cascade whose open user turn the reader is mirroring.
    :param active_turn_input_at: Its USER_INPUT step's ``createdAt`` for completion correlation.
    :param turn_completion_recorder: Callback that records a cleanly completed root turn.
    :param bridge_dir: Bridge directory used to correlate a confirmed interrupt with a turn.
    """

    seen: set[_StepKey]
    interacted: set[_StepKey]
    prefixes: dict[int, str] = field(default_factory=dict)
    delta_chunks: dict[int, int] = field(default_factory=dict)
    reasoning_prefixes: dict[int, str] = field(default_factory=dict)
    turn_active: bool = False
    goal_turn: _StepKey | None = None
    goal_has_planner_step: bool = False
    steps_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_turn_cascade_id: str | None = None
    active_turn_input_at: str | None = None
    turn_completion_recorder: Callable[[str, str], None] | None = None
    bridge_dir: Path | None = None
    planner_seen_for_turn: bool = False
    cancelled_tool_for_turn: bool = False
    interrupt_resolution_in_progress: bool = False
    posted_model_enum: str | None = None
    model_catalog: dict[str, object] | None = None
    port: int = 0
    cumulative_input_tokens: int = 0
    cumulative_output_tokens: int = 0
    cumulative_cache_read_input_tokens: int = 0
    interaction_task: asyncio.Task[None] | None = None
    surfaced_elicitations: dict[_StepKey, str] = field(default_factory=dict)
    interaction_rescans: set[asyncio.Task[None]] = field(default_factory=set)
    subagent_mirrors: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    subagent_interactions: SubagentInteractions | None = None


async def _drain_reader_tasks(state: _ReaderState) -> None:
    """
    Cancel and await the bridge, its re-scans and the sub-agent mirrors *state* owns.

    Yields once per pass so a normally-completed bridge's pending ``_clear_slot``
    callback lands in ``interaction_rescans`` before the snapshot — otherwise it
    escapes the drain and runs post-teardown. Suppresses all exceptions
    (including ``CancelledError``) so one failing task cannot orphan the rest.

    :param state: The reader/child state whose tasks to drain.
    :returns: None.
    """
    for _ in range(_INTERACTION_DRAIN_PASSES):
        await asyncio.sleep(0)
        inflight = [
            task
            for task in (
                state.interaction_task,
                *state.interaction_rescans,
                *state.subagent_mirrors.values(),
            )
            if task is not None and not task.done()
        ]
        if not inflight:
            return
        for task in inflight:
            task.cancel()
        for task in inflight:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


class _GoalDeliveryError(Exception):
    pass


async def _close_goal_turn(
    client: httpx.AsyncClient,
    session_id: str,
    state: _ReaderState,
    cascade_id: str,
    idle_summary: dict[str, object],
) -> None:
    termination_reason = idle_summary.get("latestExecutorTerminationReason")
    cancelled = termination_reason == _EXECUTOR_USER_CANCELED or (
        termination_reason is None and state.cancelled_tool_for_turn
    )
    response = await _post_event(
        client, session_id, _status_event(_STATUS_IDLE, cancelled=cancelled)
    )
    if response is None or not response.is_success:
        raise _GoalDeliveryError("could not deliver agy goal completion")
    user_input_at = state.active_turn_input_at
    if not cancelled and user_input_at is not None and state.turn_completion_recorder is not None:
        await asyncio.to_thread(state.turn_completion_recorder, cascade_id, user_input_at)
    state.turn_active = False
    state.active_turn_cascade_id = None
    state.active_turn_input_at = None
    state.planner_seen_for_turn = False
    state.cancelled_tool_for_turn = False
    state.goal_turn = None


def _goal_snapshot_matches(
    steps: list[dict[str, object]], goal_turn: _StepKey, idle_summary: dict[str, object]
) -> bool:
    # A nonempty prefix can omit the final reply, and a longer snapshot can
    # already contain work that started after this idle observation.
    step_count = idle_summary.get("stepCount")
    if isinstance(step_count, int) and step_count != len(steps):
        return False
    for step in reversed(steps):
        if _is_user_turn_step(step):
            return _step_key(step) == goal_turn
    return False


def _goal_started_or_cancelled(state: _ReaderState, idle_summary: dict[str, object]) -> bool:
    return (
        state.goal_has_planner_step
        or idle_summary.get("latestExecutorTerminationReason") == _EXECUTOR_USER_CANCELED
    )


async def _drain_idle_goal(
    *,
    port: int,
    cascade_id: str,
    client: httpx.AsyncClient,
    session_id: str,
    state: _ReaderState,
    on_pending_interaction: OnPendingInteraction,
) -> None:
    # An idle update can carry no steps. Drain the committed trajectory before
    # the server looks up the reply for the parent's wake.
    goal_turn = state.goal_turn
    if goal_turn is None:
        return
    idle_summary = await _idle_cascade_summary(port, cascade_id)
    if idle_summary is None:
        return
    # A summary that predates model work can be the idle gap before startup.
    can_close = _goal_started_or_cancelled(state, idle_summary)
    steps = await asyncio.to_thread(get_trajectory_steps, port, cascade_id)
    if not steps:
        raise AntigravityRpcError("empty trajectory at agy goal completion")
    for step in steps:
        await _process_committed_step(
            step,
            client=client,
            session_id=session_id,
            cascade_id=cascade_id,
            state=state,
            on_pending_interaction=on_pending_interaction,
        )
    if (
        can_close
        and state.turn_active
        and state.goal_turn == goal_turn
        and _goal_snapshot_matches(steps, goal_turn, idle_summary)
    ):
        await _close_goal_turn(client, session_id, state, cascade_id, idle_summary)


async def _poll_loop(
    *,
    port: int,
    cascade_id: str,
    client: httpx.AsyncClient,
    session_id: str,
    on_pending_interaction: OnPendingInteraction,
    state: _ReaderState,
    poll_interval_s: float,
    stop: StopPredicate,
) -> None:
    """
    Poll ``GetCascadeTrajectorySteps`` and mirror new committed steps.

    The Phase-1 read path (committed-only, no live deltas) — now also the
    graceful fallback when the stream errors. On each poll it reads the full
    snapshot and, for every not-yet-seen step, emits the committed items + status
    edges via :func:`_emit_step` and hands a WAITING step to the bridge once.

    A poll failure — ``httpx.HTTPError`` (transport AND non-2xx) or ``ValueError``
    (a non-JSON 200 body) — is logged and swallowed so a transient fault never
    kills the loop; the next poll recovers.

    :param port: Validated connect-RPC port.
    :param cascade_id: agy cascade id (equal to the conversation id).
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param on_pending_interaction: Async callback for a distinct WAITING
        interaction.
    :param state: Per-run shared trackers (de-dup, turn, interactions).
    :param poll_interval_s: Seconds between polls.
    :param stop: Predicate consulted once per iteration; ``True`` exits.
    :returns: None.
    """
    idle_ticks = 0
    while not stop():
        goal_turn = state.goal_turn if state.turn_active else None
        # Read status first so this poll can drain output committed before idle.
        idle_summary = (
            await _idle_cascade_summary(port, cascade_id) if goal_turn is not None else None
        )
        if idle_summary is not None and _goal_started_or_cancelled(state, idle_summary):
            idle_ticks += 1
        else:
            idle_ticks = 0
        try:
            steps = await asyncio.to_thread(get_trajectory_steps, port, cascade_id)
        except httpx.HTTPError as exc:
            _logger.warning(
                "agy RPC reader poll failed (transport/status); retrying: "
                "cascade=%s port=%s error=%r",
                cascade_id,
                port,
                exc,
            )
            await _sleep(poll_interval_s)
            continue
        except ValueError as exc:
            # A 2xx whose body was not valid JSON. Treat as transient like an
            # HTTP error: log and keep polling rather than crash the loop.
            _logger.warning(
                "agy RPC reader poll returned a non-JSON body; retrying: "
                "cascade=%s port=%s error=%r",
                cascade_id,
                port,
                exc,
            )
            await _sleep(poll_interval_s)
            continue

        try:
            for step in steps:
                await _process_committed_step(
                    step,
                    client=client,
                    session_id=session_id,
                    cascade_id=cascade_id,
                    state=state,
                    on_pending_interaction=on_pending_interaction,
                )
            if state.goal_turn != goal_turn:
                idle_ticks = 0
            if (
                goal_turn is not None
                and idle_summary is not None
                and state.turn_active
                and idle_ticks >= _QUIESCENT_TICKS_TO_CLOSE
                and _goal_snapshot_matches(steps, goal_turn, idle_summary)
            ):
                await _close_goal_turn(client, session_id, state, cascade_id, idle_summary)
        except _GoalDeliveryError as exc:
            _logger.warning(
                "agy goal delivery failed; retrying: cascade=%s error=%s", cascade_id, exc
            )

        await _sleep(poll_interval_s)


async def _stream_loop(
    *,
    port: int,
    cascade_id: str,
    client: httpx.AsyncClient,
    session_id: str,
    on_pending_interaction: OnPendingInteraction,
    state: _ReaderState,
    stop: StopPredicate,
) -> None:
    """
    Consume ``StreamAgentStateUpdates`` for live deltas + committed items.

    For each frame's ``mainTrajectoryUpdate.stepsUpdate.steps[]`` (design §10.2):

    * A PLANNER_RESPONSE step with ``status == GENERATING`` → compute the NEW
      suffix of ``plannerResponse.modifiedResponse`` past the per-``step_index``
      forwarded prefix and, when non-empty, emit one incremental
      ``external_output_text_delta`` (stable per-step ``message_id``,
      ``final=False``). The prefix tracker advances so the next frame emits only
      the next suffix — deltas never overlap or duplicate.
    * Any step reaching a committed state (DONE / non-planner result) → emit its
      committed items via :func:`map_step_to_events`, deduped by
      ``(trajectory_id, step_index)`` so the on-connect snapshot replay and the
      cumulative re-sends do not double-post. For the planner step this is the
      committed ``message`` (its deltas already preceded it, satisfying the
      flush-barrier reconciliation contract); its prefix tracker is then cleared.
    * A WAITING step → handed to the bridge exactly once.

    The stream is consumed and then RE-ENTERED while ``stop`` stays falsy (a real
    connect stream returns when the turn settles, so re-entry resumes live updates
    for the next turn). ``stop`` is consulted once per re-entry, mirroring the
    poll loop, and a small :data:`_STREAM_REENTRY_BACKOFF_S` sleep separates
    re-entries so an immediate clean trailer cannot busy-spin re-POSTing the
    stream at zero delay (the steady-state stream blocks awaiting frames, so the
    delay is paid only once per turn-settle). A transport ``httpx.HTTPError`` or a
    connect-trailer ``AntigravityRpcError`` propagates to the caller, which falls
    back to the poll loop.

    :param port: Validated connect-RPC port.
    :param cascade_id: agy cascade id (equal to the conversation id).
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param on_pending_interaction: Async callback for a distinct WAITING
        interaction.
    :param state: Per-run shared trackers (de-dup, turn, interactions, prefixes).
    :param stop: Predicate consulted once per stream (re-)entry; ``True`` exits.
    :returns: None.
    :raises httpx.HTTPError: On a stream transport failure (caller falls back).
    :raises AntigravityRpcError: On a connect end-of-stream trailer error (caller
        falls back).
    """
    while not stop():
        async for frame in stream_agent_state_updates(port, cascade_id):
            # NOTE on /clear rotation: this stream is bound to ONE cascade and only
            # ever reports THAT cascade's id, so it can NEVER observe a sibling
            # conversation — a per-frame "did the conversation change?" guard here
            # would be a guaranteed no-op. ``/clear`` rotation is handled OUT OF
            # BAND by :func:`_watch_for_rotation` (via ``GetAllCascadeTrajectories``,
            # which lists every live root cascade); on detection ``supervise_reader``
            # flips this loop's ``stop`` and returns the new cascade id so
            # :func:`run_reader_with_bridge` rotates the Omnigent session + rebinds.
            async with state.steps_lock:
                for step in _frame_steps(frame):
                    await _process_stream_step(
                        step,
                        client=client,
                        session_id=session_id,
                        cascade_id=cascade_id,
                        state=state,
                        on_pending_interaction=on_pending_interaction,
                    )
                if (
                    state.turn_active
                    and state.goal_turn is not None
                    and frame.get("status") == _CASCADE_RUN_STATUS_IDLE
                    and frame.get("fullyIdle") is True
                ):
                    await _drain_idle_goal(
                        port=port,
                        cascade_id=cascade_id,
                        client=client,
                        session_id=session_id,
                        state=state,
                        on_pending_interaction=on_pending_interaction,
                    )
        # Backoff before re-opening the stream so an immediate clean trailer
        # (no frames) cannot busy-spin re-POSTing at zero delay. Skipped when
        # asked to stop so a shutdown is not delayed by the settle backoff.
        if not stop():
            await _sleep(_STREAM_REENTRY_BACKOFF_S)


def _frame_steps(frame: dict[str, object]) -> list[dict[str, object]]:
    """
    Extract the trajectory steps from one ``StreamAgentStateUpdates`` frame.

    The steps live at ``mainTrajectoryUpdate.stepsUpdate.steps[]`` (design
    §10.2). A frame without that path (e.g. a non-trajectory update) yields no
    steps. Only dict entries are returned so a malformed step never crashes the
    loop.

    :param frame: One parsed DATA-frame ``update`` dict from the stream.
    :returns: The frame's step dicts (possibly empty).
    """
    main = frame.get("mainTrajectoryUpdate")
    if not isinstance(main, dict):
        return []
    steps_update = main.get("stepsUpdate")
    if not isinstance(steps_update, dict):
        return []
    steps = steps_update.get("steps")
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


async def _needs_standalone_cancel_marker(cascade_id: str, state: _ReaderState) -> bool:
    """Let the runner own its confirmed stop marker; render TUI-only cancels here."""
    if state.bridge_dir is None or state.active_turn_input_at is None:
        return True
    turn = (cascade_id, state.active_turn_input_at)
    pending = await asyncio.to_thread(read_pending_agy_interrupt, state.bridge_dir)
    if pending is not None and pending[:2] == turn:
        expires = _parse_activity_timestamp(pending[3])
        while expires is not None and datetime.now(UTC) < expires:
            confirmed = await asyncio.to_thread(read_confirmed_agy_interrupt, state.bridge_dir)
            if confirmed is not None and confirmed[:2] == turn and confirmed[2] == pending[2]:
                return False
            if await asyncio.to_thread(read_pending_agy_interrupt, state.bridge_dir) != pending:
                break
            await asyncio.sleep(0.05)
    confirmed = await asyncio.to_thread(read_confirmed_agy_interrupt, state.bridge_dir)
    return confirmed is None or confirmed[:2] != turn


async def _process_committed_step(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    state: _ReaderState,
    on_pending_interaction: OnPendingInteraction,
    close_on_reply: bool = True,
) -> None:
    """
    Emit one step's committed items + status edges + interaction (poll path).

    De-dups by :func:`_step_key` against ``state.seen`` so a re-read posts
    nothing, then emits via :func:`_emit_step` and hands a WAITING step to the
    bridge once. This is the committed-only path (no deltas).

    De-dup is only RECORDED once the step is *settled* (:func:`_is_settled`): a
    tool-result step is observed non-contiguously through PENDING/RUNNING/WAITING
    before DONE (verified in the live fixtures), and the mapper emits its output
    only at DONE. Marking it ``seen`` on a pre-DONE sighting (where the mapper
    returns ``[]``) would dedup the later DONE and silently DROP the output —
    likelier on the stream path, which observes every intermediate status frame
    than on the coarse poll. So a not-yet-settled step is re-emitted (a safe
    no-op: it maps to ``[]`` and fires no status edge) until it settles, and the
    interaction is still handed off via its own ``interacted`` dedup meanwhile.

    :param step: One RPC step dict.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param cascade_id: agy cascade id (namespaces ids).
    :param state: Per-run shared trackers.
    :param on_pending_interaction: Async callback for a distinct interaction.
    :param close_on_reply: Whether a text reply can close the turn without a status check.
    :returns: None.
    """
    key = _step_key(step)
    if key not in state.seen:
        was_turn_active = state.turn_active
        if _is_user_turn_step(step):
            if _is_goal_input(step):
                state.goal_turn = key
                state.goal_has_planner_step = False
            elif was_turn_active and state.goal_turn is not None:
                state.goal_turn = key
            else:
                state.goal_turn = None
            # Every user input starts its own planner and interrupt state, steers included.
            state.planner_seen_for_turn = False
            state.cancelled_tool_for_turn = False
            input_at = _user_input_step_created_at(step)
            if not was_turn_active:
                state.active_turn_cascade_id = cascade_id
                state.active_turn_input_at = input_at
            elif input_at is not None:
                # A steer into the open turn: the turn now finishes its latest input.
                state.active_turn_input_at = input_at
        # Close any live block for this step BEFORE its committed item. Done
        # here rather than in the stream handler because the poll loop commits
        # through this same function: closing in only one path leaves every
        # poll-committed step permanently in-flight, and the server then
        # replays it to each later subscriber as a stale duplicate.
        interrupted = _is_cancelled_planner_error(step)
        cancelled_tool = (
            state.turn_active and _is_tool_step(step) and step.get("status") == _STATUS_CANCELED
        )
        if state.turn_active and step.get("type") == _TYPE_PLANNER_RESPONSE:
            state.planner_seen_for_turn = True
            if state.goal_turn is not None:
                state.goal_has_planner_step = True
        if cancelled_tool:
            state.cancelled_tool_for_turn = True
        if interrupted or cancelled_tool:
            state.interrupt_resolution_in_progress = True
        try:
            standalone_cancel = interrupted and await _needs_standalone_cancel_marker(
                cascade_id, state
            )
            # A cancelled tool can also be followed by a recovery planner. Only
            # the stop marker proves this turn, rather than just the tool, ended.
            if cancelled_tool:
                interrupted = not await _needs_standalone_cancel_marker(cascade_id, state)
            # The reader may discover the user step after the runner stopped it.
            suppress_running = (
                _is_user_turn_step(step)
                and not state.turn_active
                and not await _needs_standalone_cancel_marker(cascade_id, state)
            )
            await _close_planner_delta_stream(
                step,
                client=client,
                session_id=session_id,
                cascade_id=cascade_id,
                prefixes=state.prefixes,
                delta_chunks=state.delta_chunks,
            )
            state.turn_active = await _emit_step(
                step,
                client=client,
                session_id=session_id,
                cascade_id=cascade_id,
                turn_active=state.turn_active,
                close_on_reply=close_on_reply and state.goal_turn is None,
                require_reply_persistence=state.goal_turn is not None,
                interrupted=interrupted,
                standalone_cancel=standalone_cancel,
                suppress_running=suppress_running,
            )
        finally:
            if interrupted or cancelled_tool:
                state.interrupt_resolution_in_progress = False
        if _is_settled(step):
            state.seen.add(key)
        if was_turn_active and not state.turn_active:
            state.goal_turn = None
            completion_cascade_id = state.active_turn_cascade_id or cascade_id
            user_input_at = state.active_turn_input_at
            if (
                user_input_at is not None
                and not _step_is_error_planner(step)
                and not interrupted
                and state.turn_completion_recorder is not None
            ):
                await asyncio.to_thread(
                    state.turn_completion_recorder, completion_cascade_id, user_input_at
                )
            state.active_turn_cascade_id = None
            state.active_turn_input_at = None
            state.planner_seen_for_turn = False
            state.cancelled_tool_for_turn = False
        # Telemetry: model-change detection on USER_INPUT (design §10.4).
        await _maybe_emit_model_change(
            step,
            client=client,
            session_id=session_id,
            state=state,
        )
        # Telemetry: token usage on PLANNER_RESPONSE DONE (design §10.3).
        await _maybe_emit_session_usage(
            step,
            client=client,
            session_id=session_id,
            state=state,
        )
    _maybe_handle_interaction(
        step,
        key=key,
        cascade_id=cascade_id,
        state=state,
        on_pending_interaction=on_pending_interaction,
    )
    # Inverse of the above (#1200, direction 2): if a step we previously surfaced
    # is now NO LONGER WAITING (answered in the agy TUI, or agy timed out), withdraw
    # the parked web card so it does not linger. Runs unconditionally — including
    # for an already-``seen`` step — because a WAITING step is not ``seen`` until it
    # settles, so its terminal transition arrives as a fresh (not-yet-seen) step
    # here; the dedup lives in ``surfaced_elicitations`` (popped on first withdraw).
    await _maybe_withdraw_interaction(
        step,
        key=key,
        client=client,
        session_id=session_id,
        state=state,
    )
    # Sub-agents: an INVOKE_SUBAGENT step names its children as soon as they are
    # spawned, long before the step settles. Runs unconditionally (like the
    # interaction handoff above) so the rail fills WHILE they work rather than
    # when they all finish; the dedup lives in ``subagent_mirrors``.
    await _maybe_mirror_subagents(
        step,
        client=client,
        session_id=session_id,
        cascade_id=cascade_id,
        state=state,
    )


def _subagent_pairs(step: dict[str, object]) -> list[tuple[dict[str, object], str]]:
    """
    Pair an INVOKE_SUBAGENT step's specs with the child cascade ids they spawned.

    agy fills ``invokeSubagent.results[]`` positionally against
    ``invokeSubagent.subagents[]``, and populates a result's ``conversationId``
    as soon as that child exists — the step itself stays RUNNING until every
    child finishes. A spec whose result has no id yet is skipped and picked up on
    a later frame.

    :param step: A step dict, of any type.
    :returns: ``(spec, child cascade id)`` pairs, empty for a non-subagent step.
    """
    body = step.get("invokeSubagent")
    if not isinstance(body, dict):
        return []
    specs = body.get("subagents")
    results = body.get("results")
    if not isinstance(specs, list) or not isinstance(results, list):
        return []
    pairs: list[tuple[dict[str, object], str]] = []
    for spec, result in zip(specs, results, strict=False):
        if not isinstance(spec, dict) or not isinstance(result, dict):
            continue
        child_id = result.get("conversationId")
        if isinstance(child_id, str) and child_id:
            pairs.append((spec, child_id))
    return pairs


async def _register_subagent_child(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    spec: dict[str, object],
    child_cascade_id: str,
    tool_call_id: str,
) -> str | None:
    """
    Register one agy sub-agent with the server and return its child session id.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: PARENT Omnigent conversation id.
    :param spec: One ``invokeSubagent.subagents[]`` entry.
    :param child_cascade_id: The child's agy conversation id.
    :param tool_call_id: The INVOKE_SUBAGENT step's mirrored call id, so the
        child links back to the tool card that spawned it.
    :returns: The minted child conversation id, or ``None`` when the server
        rejected the registration (logged; the sub-agent is simply not mirrored).
    """
    role = spec.get("role")
    agent_type = spec.get("typeName")
    payload: dict[str, object] = {
        "type": "external_antigravity_subagent_start",
        "data": {
            "cascade_id": child_cascade_id,
            "role": role if isinstance(role, str) else "",
            "agent_type": agent_type if isinstance(agent_type, str) else "",
            "tool_call_id": tool_call_id,
        },
    }
    try:
        response = await client.post(
            f"/v1/sessions/{url_component(session_id)}/events", json=payload
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        _logger.warning(
            "agy sub-agent registration failed; not mirroring it: parent=%s child=%s error=%r",
            session_id,
            child_cascade_id,
            exc,
        )
        return None
    child_session_id = body.get("child_session_id") if isinstance(body, dict) else None
    if not isinstance(child_session_id, str) or not child_session_id:
        _logger.warning(
            "agy sub-agent registration returned no child_session_id: parent=%s child=%s",
            session_id,
            child_cascade_id,
        )
        return None
    return child_session_id


async def _idle_cascade_summary(port: int, cascade_id: str) -> dict[str, object] | None:
    """
    Ask agy whether a cascade has stopped running.

    Missing status or an RPC failure keeps the mirror alive for the next poll.

    :param port: agy connect-RPC port.
    :param cascade_id: The agy conversation id.
    :returns: The cascade summary when it reports idle.
    """
    try:
        body = await asyncio.to_thread(get_all_cascade_trajectories, port)
    except (httpx.HTTPError, ValueError) as exc:
        _logger.warning(
            "agy idle check failed; still mirroring: cascade=%s error=%r",
            cascade_id,
            exc,
        )
        return None
    summaries = body.get("trajectorySummaries")
    if isinstance(summaries, dict) and _cascade_is_idle(summaries, cascade_id):
        return summaries[cascade_id]
    return None


async def _subagent_cascade_is_idle(port: int, child_cascade_id: str) -> bool:
    return await _idle_cascade_summary(port, child_cascade_id) is not None


def _subagent_turn_step(step: dict[str, object], parent_cascade_id: str) -> dict[str, object]:
    """Treat a parent's structured assignment as the input to its child's turn."""
    message = step.get("systemMessage")
    if not isinstance(message, dict) or message.get("eventType") != "agent_message":
        return step
    assignment = message.get("agentMessage")
    if not isinstance(assignment, dict) or assignment.get("sender") != parent_cascade_id:
        return step
    content = assignment.get("content")
    if not isinstance(content, str) or not content.strip() or step.get("status") != _STATUS_DONE:
        return step
    return {**step, "type": _TYPE_USER_INPUT, "userInput": {"userResponse": content}}


def _subagent_schedule_state(
    steps: list[dict[str, object]],
) -> Literal["running", "awaiting_notification"] | None:
    """Find one-shot timers still running or waiting for their own wake notification."""
    fired: set[str] = set()
    notified: set[str] = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        message = step.get("systemMessage")
        if isinstance(message, dict) and message.get("eventType") == "task_notification":
            agent_message = message.get("agentMessage")
            if isinstance(agent_message, dict) and isinstance(
                sender := agent_message.get("sender"), str
            ):
                notified.add(sender)
        if (_tool_call_block(step) or {}).get("name") != "schedule":
            continue
        generic = step.get("generic")
        result = generic.get("result") if isinstance(generic, dict) else None
        payload = result.get("payload") if isinstance(result, dict) else None
        if not isinstance(payload, dict) or payload.get("mode") != "timer":
            continue
        if step.get("status") == "CORTEX_STEP_STATUS_RUNNING":
            return "running"
        details = step.get("taskDetails")
        task_id = details.get("id") if isinstance(details, dict) else None
        if (
            step.get("status") == _STATUS_DONE
            and payload.get("outcome") == "fired"
            and isinstance(task_id, str)
        ):
            fired.add(task_id)
    return "awaiting_notification" if fired - notified else None


async def _mirror_subagent_cascade(
    *,
    port: int,
    parent_cascade_id: str,
    child_cascade_id: str,
    client: httpx.AsyncClient,
    child_session_id: str,
    parent_session_id: str | None = None,
    subagent_interactions: SubagentInteractions | None = None,
) -> None:
    """
    Mirror one sub-agent cascade into its Omnigent child session until it ends.

    A sub-agent cascade is an ordinary cascade on the SAME agy RPC port, so this
    is the committed-only poll path pointed at the child — the same mapper, the
    same status edges. Its ``_ReaderState`` is private to the child so its
    de-dup and turn flag cannot collide with the parent's.

    A child can post a reply and yield while a scheduled task is still running.
    Mirror its replies immediately and close only after its own cascade is idle
    and its scheduled work has finished, and never while its bridge is still asking,
    a surfaced card is still up, or one of its own sub-agents is still mirrored. A
    card that ended unanswered is offered again at the next idle check. A terminal
    planner error still fails the turn. The caller cancels the mirror on teardown;
    any card still up when it stops is withdrawn.

    :param port: agy connect-RPC port (shared with the parent).
    :param parent_cascade_id: The cascade assigning work to this child.
    :param child_cascade_id: The sub-agent's agy conversation id.
    :param client: HTTP client for Omnigent event posts.
    :param child_session_id: The Omnigent child conversation to mirror into.
    :param parent_session_id: The parent conversation, named in the child's logs.
    :param subagent_interactions: Builds the child's interaction handler, so its
        WAITING steps get cards; ``None`` leaves them unanswered.
    :returns: None.
    """

    async def _no_interaction(_cascade: str, _port: int, _pending: PendingInteraction) -> None:
        """No interaction bridge was wired for sub-agents."""
        return

    child_state = _ReaderState(
        seen=set(),
        interacted=set(),
        port=port,
        subagent_interactions=subagent_interactions,
    )

    def _record_card(pending: PendingInteraction, elicitation_id: str) -> None:
        # The bridge may ask again for agy's retry of a step; track the card it shows.
        key = _interaction_key(pending)
        child_state.interacted.add(key)
        child_state.surfaced_elicitations[key] = elicitation_id

    on_interaction = (
        subagent_interactions(child_session_id, parent_session_id, _record_card)
        if subagent_interactions is not None
        else _no_interaction
    )
    turn_opened = False
    quiet_polls = 0
    quiescent_window = _SUBAGENT_QUIESCENT_POLLS
    check_idle = False
    try:
        while True:
            # Read status before the snapshot so any final output is drained first.
            checked = check_idle
            idle = checked and await _subagent_cascade_is_idle(port, child_cascade_id)
            try:
                steps = await asyncio.to_thread(get_trajectory_steps, port, child_cascade_id)
            except (httpx.HTTPError, ValueError) as exc:
                _logger.warning(
                    "agy sub-agent poll failed; retrying: child=%s error=%r",
                    child_cascade_id,
                    exc,
                )
                await _sleep(_SUBAGENT_POLL_INTERVAL_S)
                continue
            mirrored_before = len(child_state.seen)
            last_step = steps[-1] if steps else None
            new_reply = (
                isinstance(last_step, dict)
                and _step_key(last_step) not in child_state.seen
                and _is_assistant_text_close_step(last_step)
            )
            for step in steps:
                if not isinstance(step, dict):
                    continue
                await _process_committed_step(
                    _subagent_turn_step(step, parent_cascade_id),
                    client=client,
                    session_id=child_session_id,
                    cascade_id=child_cascade_id,
                    state=child_state,
                    on_pending_interaction=on_interaction,
                    close_on_reply=False,
                )
                if child_state.turn_active:
                    turn_opened = True
            if turn_opened and not child_state.turn_active:
                return  # terminal planner error already posted
            schedule_state = _subagent_schedule_state(steps)
            if len(child_state.seen) != mirrored_before:
                quiet_polls = 0
                # A fired timer may be visible before its wake, even on the very first poll.
                check_idle = new_reply and child_state.turn_active and schedule_state is None
                quiescent_window = 1 if check_idle else _SUBAGENT_QUIESCENT_POLLS
                continue
            # A live bridge is still asking, possibly about agy's retry of the step.
            bridge = child_state.interaction_task
            asking = bridge is not None and not bridge.done()
            # ``invoke_subagent`` does not wait, so a child can go idle while its own
            # sub-agents still work; closing it would take them and their cards down.
            delegating = any(not task.done() for task in child_state.subagent_mirrors.values())
            # Cards still up: the step still waits, or its withdrawal has not landed yet.
            # agy can call such a child idle.
            unanswered = {
                key
                for step in steps
                if isinstance(step, dict)
                and (key := _step_key(step)) in child_state.surfaced_elicitations
            }
            if checked and unanswered and not asking:
                # No bridge waits on them (hook timeout or rejection, a failed delivery),
                # so offer each still-waiting step again rather than hold the child on nothing.
                child_state.interacted.difference_update(unanswered)
            finished = idle and schedule_state != "running"
            if finished and not (asking or delegating or unanswered):
                _logger.info(
                    "agy sub-agent finished: child=%s session=%s",
                    child_cascade_id,
                    child_session_id,
                )
                await _post_event(client, child_session_id, _status_event(_STATUS_IDLE))
                return
            quiet_polls += 1
            check_idle = (
                child_state.turn_active
                and schedule_state != "running"
                and quiet_polls >= quiescent_window
            )
            if check_idle:
                quiet_polls = 0
                quiescent_window = min(quiescent_window * 2, _SUBAGENT_QUIESCENT_POLLS_MAX)
            await _sleep(_SUBAGENT_POLL_INTERVAL_S)
    finally:
        try:
            # Nobody can answer a card once its child stops being mirrored.
            await _withdraw_open_cards(client, child_session_id, child_state)
        finally:
            # A child's steps run this same path, so a NESTED ``INVOKE_SUBAGENT``
            # registers its grandchild here rather than in the parent's tracker,
            # which the reader's teardown drain is the only thing that walks. Each
            # mirror therefore takes its own descendants and parked cards down with it.
            await _drain_reader_tasks(child_state)


async def _withdraw_open_cards(
    client: httpx.AsyncClient, session_id: str, state: _ReaderState
) -> None:
    """
    Withdraw every card *state* still shows, each post bounded so a stop cannot hang.

    :param client: HTTP client for Omnigent event posts.
    :param session_id: The session hosting the cards, e.g. ``"conv_child456"``.
    :param state: The mirror state whose ``surfaced_elicitations`` to withdraw.
    :returns: None.
    """
    for elicitation_id in list(state.surfaced_elicitations.values()):
        try:
            async with asyncio.timeout(_STOP_WITHDRAW_TIMEOUT_S):
                await _post_external_elicitation_resolved(client, session_id, elicitation_id)
        except TimeoutError:
            _logger.warning(
                "agy sub-agent card withdrawal timed out; it may linger: session=%s "
                "elicitation_id=%s",
                session_id,
                elicitation_id,
            )
    state.surfaced_elicitations.clear()


async def _maybe_mirror_subagents(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    state: _ReaderState,
) -> None:
    """
    Start a mirror for each sub-agent an INVOKE_SUBAGENT step has spawned.

    agy runs each sub-agent as its own cascade rather than inlining it in the
    parent transcript, so without this the parent shows one opaque tool call and
    the Agents rail stays empty — the sub-agents' work is invisible in the web UI
    even though agy hands us their ids.

    Idempotent: a child already being mirrored is skipped, so a re-read of the
    step starts nothing new. The step's own status is deliberately NOT consulted:
    ``invoke_subagent`` is fire-and-forget, reaching DONE while the child it
    spawned is still working, so each mirror decides for itself when its child is
    finished.

    :param step: One RPC step dict, of any type.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: PARENT Omnigent conversation id.
    :param cascade_id: PARENT agy cascade id.
    :param state: Per-run trackers holding the mirror tasks.
    :returns: None.
    """
    pairs = _subagent_pairs(step)
    if not pairs:
        return
    tool_call_id = _tool_call_id(step, cascade_id)
    for spec, child_cascade_id in pairs:
        if child_cascade_id in state.subagent_mirrors:
            continue
        child_session_id = await _register_subagent_child(
            client=client,
            session_id=session_id,
            spec=spec,
            child_cascade_id=child_cascade_id,
            tool_call_id=tool_call_id,
        )
        if child_session_id is None:
            continue
        task = asyncio.create_task(
            _mirror_subagent_cascade(
                port=state.port,
                parent_cascade_id=cascade_id,
                child_cascade_id=child_cascade_id,
                client=client,
                child_session_id=child_session_id,
                parent_session_id=session_id,
                subagent_interactions=state.subagent_interactions,
            )
        )
        state.subagent_mirrors[child_cascade_id] = task
        _logger.info(
            "agy sub-agent mirroring started: parent=%s child_cascade=%s child_session=%s role=%r",
            session_id,
            child_cascade_id,
            child_session_id,
            spec.get("role"),
        )


def _is_settled(step: dict[str, object]) -> bool:
    """
    Return whether a step has reached a state safe to record as de-duped.

    A step is settled when re-emitting it can produce nothing new, so recording
    its identity in ``seen`` will not drop later content:

    * a USER_INPUT step (always terminal; maps to one user message);
    * any step whose ``status`` is terminal — DONE (the mapper emits its content)
      or ERROR (the command failed before producing output, so none is coming).

    A PENDING/RUNNING/WAITING/GENERATING step is NOT settled: its content (if
    any) only appears at DONE, so it must stay re-evaluable until then.

    :param step: One RPC step dict.
    :returns: ``True`` when the step is terminal or a USER_INPUT.
    """
    if step.get("type") == _TYPE_USER_INPUT:
        return True
    return step.get("status") in _TERMINAL_STATUSES


async def _process_stream_step(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    state: _ReaderState,
    on_pending_interaction: OnPendingInteraction,
) -> None:
    """
    Emit one streamed step: incremental deltas, then committed items on DONE.

    Dispatch by step ``status`` (design §10.2 discriminator):

    * A GENERATING PLANNER_RESPONSE emits the NEW suffix of its growing reasoning
      (``plannerResponse.thinking``) as an ``output_reasoning_delta`` and then the
      NEW suffix of its growing text (``modifiedResponse``) as an
      ``output_text_delta`` — reasoning FIRST (§10.2: thinking streams before the
      response). No committed item yet; the step is NOT added to ``state.seen`` so
      its eventual DONE frame still commits.
    * Any other step is routed through the committed path
      (:func:`_process_committed_step`): DONE planner → the committed ``message``
      (deltas already preceded it); tool-result DONE → ``function_call_output``;
      WAITING → the bridge. Committing a planner step clears its text + reasoning
      prefix trackers.

    :param step: One RPC step dict from a stream frame.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param cascade_id: agy cascade id (namespaces ids + message ids).
    :param state: Per-run shared trackers (incl. the per-step prefix trackers).
    :param on_pending_interaction: Async callback for a distinct interaction.
    :returns: None.
    """
    if _is_generating_planner(step):
        if _step_key(step) in state.seen:
            return
        if state.turn_active:
            state.planner_seen_for_turn = True
        # Reasoning precedes the response (§10.2), so emit its delta first.
        await _emit_partial_reasoning_delta(
            step,
            client=client,
            session_id=session_id,
            reasoning_prefixes=state.reasoning_prefixes,
        )
        await _emit_partial_delta(
            step,
            client=client,
            session_id=session_id,
            cascade_id=cascade_id,
            prefixes=state.prefixes,
            delta_chunks=state.delta_chunks,
        )
        return

    # ``_process_committed_step`` closes the live block before committing, on
    # both this path and the poll loop's.
    await _process_committed_step(
        step,
        client=client,
        session_id=session_id,
        cascade_id=cascade_id,
        state=state,
        on_pending_interaction=on_pending_interaction,
    )
    # Once committed, the live block is retired by the committed message; drop both
    # prefix trackers so a later same-index step (e.g. an agy timeout-retry reusing
    # the slot) starts a fresh delta stream rather than diffing against stale text.
    idx = _step_index(step)
    if idx is not None:
        state.prefixes.pop(idx, None)
        state.delta_chunks.pop(idx, None)
        state.reasoning_prefixes.pop(idx, None)


def _committed_planner_text(step: dict[str, object]) -> str | None:
    """
    Return a DONE planner step's committed text, or ``None`` when it has none.

    Mirrors the mapper's precedence — ``modifiedResponse`` (post-moderation) over
    ``response`` — so the closing delta leaves the server's buffered text
    byte-equal to the item the mapper commits.

    :param step: One RPC step dict.
    :returns: The committed assistant text, or ``None`` for a non-planner step or
        one carrying no text (an intermediate planner that only made tool calls).
    """
    if step.get("type") != _TYPE_PLANNER_RESPONSE:
        return None
    planner = step.get("plannerResponse")
    if not isinstance(planner, dict):
        return None
    for key in ("modifiedResponse", "response"):
        text = planner.get(key)
        if isinstance(text, str) and text:
            return text
    return None


async def _close_planner_delta_stream(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    prefixes: dict[int, str],
    delta_chunks: dict[int, int],
) -> None:
    """
    Flush a committed planner step's remaining suffix as a ``final=True`` delta.

    agy's last GENERATING frame usually lags the committed text, so the streamed
    prefix is a truncated version of what commits. Emitting the difference here —
    and marking the stream final — satisfies both of the server's retirement
    conditions, letting the in-flight entry be dropped instead of replayed to
    every later subscriber.

    No-ops for a step that never streamed (no prefix tracker) and carries no
    committed text, so intermediate tool-call-only planner steps stay silent.
    A step whose stream is already byte-complete still gets the empty closing
    delta, because ``final`` is what marks it retirable.

    :param step: The committed step being processed.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param cascade_id: agy cascade id (namespaces the message id).
    :param prefixes: Per-step forwarded-text trackers.
    :param delta_chunks: Per-step emitted-chunk counters (see
        :func:`_next_delta_index`).
    """
    idx = _step_index(step)
    if idx is None:
        return
    text = _committed_planner_text(step)
    if text is None:
        return
    forwarded = prefixes.get(idx)
    if forwarded is None:
        # Never streamed (committed straight from a poll frame): the committed
        # item stands alone, so there is no live block to close.
        return
    suffix = text[len(forwarded) :] if text.startswith(forwarded) else text
    await _post_event(
        client,
        session_id,
        output_text_delta_event(
            conversation_id=cascade_id,
            step_idx=idx,
            delta=suffix,
            final=True,
            index=_next_delta_index(delta_chunks, idx),
        ),
    )
    # What the server's buffer now holds — which is the committed text only when
    # the stream was a true prefix of it. Keeps the tracker's meaning intact for
    # the poll path, which does not clear it per step.
    prefixes[idx] = forwarded + suffix


def _next_delta_index(delta_chunks: dict[int, int], idx: int) -> int:
    """
    Return the next text-delta ``index`` for planner step *idx*, and count it.

    The server orders a message's chunks by this value and drops any that does
    not exceed the last one it accepted, so it must only ever go up. A plain
    per-step counter is the only thing that guarantees that: the forwarded byte
    offset does not, because a shorter post-moderation rewrite re-anchors the
    prefix tracker downwards, and the closing ``final`` chunk that follows would
    then be dropped — leaving the message un-retired and replayed.

    :param delta_chunks: Per-``step_index`` emitted-chunk counter (mutated here).
    :param idx: The planner step's trajectory index.
    :returns: The index to stamp on this chunk, starting at 0 per step.
    """
    current = delta_chunks.get(idx, 0)
    delta_chunks[idx] = current + 1
    return current


def _is_generating_planner(step: dict[str, object]) -> bool:
    """
    Return whether a step is a PLANNER_RESPONSE still generating its text.

    Only such a step contributes incremental ``output_text_delta`` events; every
    other status/type is handled by the committed path.

    :param step: One RPC step dict.
    :returns: ``True`` for a ``CORTEX_STEP_TYPE_PLANNER_RESPONSE`` whose
        ``status`` is ``CORTEX_STEP_STATUS_GENERATING``.
    """
    return step.get("type") == _TYPE_PLANNER_RESPONSE and step.get("status") == _STATUS_GENERATING


def _partial_planner_text(step: dict[str, object]) -> str | None:
    """
    Extract the growing partial assistant text from a GENERATING planner step.

    The partial lives at ``plannerResponse.modifiedResponse`` (design §10.2);
    ``response`` is absent during generation. Returns ``None`` when the planner
    block or the partial field is missing.

    :param step: A GENERATING PLANNER_RESPONSE step dict.
    :returns: The current cumulative ``modifiedResponse`` text, or ``None``.
    """
    planner = step.get("plannerResponse")
    if not isinstance(planner, dict):
        return None
    modified = planner.get("modifiedResponse")
    return modified if isinstance(modified, str) else None


def _partial_planner_thinking(step: dict[str, object]) -> str | None:
    """
    Extract the growing reasoning text from a GENERATING planner step.

    Gemini Thinking-model variants stream chain-of-thought at
    ``plannerResponse.thinking`` (design §10.2), which grows across frames like
    ``modifiedResponse``. Non-thinking models omit the field. Returns ``None``
    when the planner block or the ``thinking`` field is missing (no reasoning to
    surface — the no-regression case for plain text streaming).

    :param step: A GENERATING PLANNER_RESPONSE step dict.
    :returns: The current cumulative ``thinking`` text, or ``None``.
    """
    planner = step.get("plannerResponse")
    if not isinstance(planner, dict):
        return None
    thinking = planner.get("thinking")
    return thinking if isinstance(thinking, str) else None


async def _emit_partial_delta(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    prefixes: dict[int, str],
    delta_chunks: dict[int, int],
) -> None:
    """
    Emit the NEW suffix of a GENERATING planner step's partial text as a delta.

    Frames are cumulative snapshots, so the reader prefix-diffs: the delta is
    ``modifiedResponse`` minus the prefix already forwarded for this step's
    ``step_index``. When the new cumulative text does not extend the forwarded
    prefix (a no-growth re-send, or a non-extending rewrite), nothing is emitted.
    The tracker then advances to the full cumulative text so subsequent frames
    emit only further growth — deltas never overlap or duplicate, and they
    concatenate to the full text.

    :param step: A GENERATING PLANNER_RESPONSE step dict.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param cascade_id: agy cascade id (namespaces the stable message id).
    :param prefixes: Per-``step_index`` forwarded-prefix tracker (mutated here).
    :param delta_chunks: Per-``step_index`` emitted-chunk counter (mutated here;
        see :func:`_next_delta_index`).
    :returns: None.
    """
    idx = _step_index(step)
    if idx is None:
        return
    text = _partial_planner_text(step)
    if text is None:
        return
    forwarded = prefixes.get(idx, "")
    # Register the step as streaming even when this frame yields nothing, so the
    # committed close still knows there is a live block of ours to retire.
    prefixes.setdefault(idx, "")
    # Only forward growth that extends what we already sent. A frame that does not
    # start with the forwarded prefix (a non-monotonic rewrite) or that has not
    # grown yields no delta — and MUST NOT move the tracker: it records what the
    # server has actually received, so re-anchoring it to text we never sent would
    # cut the next delta from the wrong offset and repeat the overlap.
    if text.startswith(forwarded) and len(text) > len(forwarded):
        suffix = text[len(forwarded) :]
        await _post_event(
            client,
            session_id,
            output_text_delta_event(
                conversation_id=cascade_id,
                step_idx=idx,
                delta=suffix,
                final=False,
                index=_next_delta_index(delta_chunks, idx),
            ),
        )
        prefixes[idx] = text


async def _emit_partial_reasoning_delta(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    reasoning_prefixes: dict[int, str],
) -> None:
    """
    Emit the NEW suffix of a GENERATING planner step's ``thinking`` as a delta.

    The reasoning analogue of :func:`_emit_partial_delta`: ``thinking`` is a
    cumulative snapshot per frame, so the reader prefix-diffs against the suffix
    already forwarded for this step's ``step_index`` and emits only the growth.
    A no-growth re-send (or a non-extending rewrite) emits nothing; the tracker
    still advances, which is where this deliberately diverges from the text
    path — see the comment on the re-anchor below.

    The step's FIRST reasoning delta carries ``started=True`` (keyed off the
    prefix tracker being absent for the step) so the server precedes it with one
    ``response.reasoning.started``; later deltas pass ``False``. A planner with no
    ``thinking`` field never enters the emit branch — no reasoning events, no
    regression to the text stream. (No cascade id is needed: the SPA reasoning
    block is not keyed by a per-step id the way the text deltas' ``message_id``
    is — see :func:`output_reasoning_delta_event`.)

    :param step: A GENERATING PLANNER_RESPONSE step dict.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param reasoning_prefixes: Per-``step_index`` forwarded-prefix tracker
        (mutated here); a step's first emitted delta also records its membership.
    :returns: None.
    """
    idx = _step_index(step)
    if idx is None:
        return
    text = _partial_planner_thinking(step)
    if text is None:
        return
    # Absent ⇒ this is the step's first reasoning delta (carries ``started``).
    started = idx not in reasoning_prefixes
    forwarded = reasoning_prefixes.get(idx, "")
    # As on the text path, only forward growth that extends the forwarded prefix.
    if text.startswith(forwarded) and len(text) > len(forwarded):
        suffix = text[len(forwarded) :]
        await _post_event(
            client,
            session_id,
            output_reasoning_delta_event(
                step_idx=idx,
                delta=suffix,
                started=started,
            ),
        )
    # Re-anchored unconditionally, DELIBERATELY unlike the text path (which only
    # advances on an emitted delta). Reasoning has no committed close to flush the
    # remainder, so freezing the tracker on a rewrite would drop the rest of the
    # thinking outright; the text path can freeze safely because
    # ``_close_planner_delta_stream`` sends whatever is left. The cost here is that
    # a rewrite can repeat an overlap in the reasoning block — cosmetic, and not
    # part of the message the server retires by byte-equality.
    reasoning_prefixes[idx] = text


async def _emit_step(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    cascade_id: str,
    turn_active: bool,
    close_on_reply: bool = True,
    require_reply_persistence: bool = False,
    interrupted: bool = False,
    standalone_cancel: bool = False,
    suppress_running: bool = False,
) -> bool:
    """
    Emit one new step's status edges + mapped conversation items.

    Replicates the transcript parser's ordering: a RUNNING status edge (when this
    step opens a turn) is posted BEFORE the step's items, and an IDLE edge (when
    this step closes the turn) AFTER them. Status edges fire only on a real
    transition, deduped via the ``turn_active`` flag threaded through the loop.

    :param step: One new (not-yet-seen) RPC step dict.
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id to mirror into.
    :param cascade_id: agy cascade id (namespaces response/call ids).
    :param turn_active: Whether a turn is currently considered open on entry.
    :param close_on_reply: Whether a text reply can close the turn without a status check.
    :param interrupted: Whether this step ended in a user cancellation.
    :param suppress_running: Whether this turn was already confirmed interrupted.
    :returns: The updated ``turn_active`` flag after this step.
    """
    if _is_user_turn_step(step) and not turn_active:
        turn_active = True
        if not suppress_running:
            await _post_event(client, session_id, _status_event(_STATUS_RUNNING))

    events = map_step_to_events(step, conversation_id=cascade_id)
    if standalone_cancel:
        events.append(_user_message_event(text="[Request interrupted by user]"))
    for event in events:
        # The server deduplicates replayed items across reader/process restarts.
        # Include item type so a tool call and its result remain separate items.
        identity = json.dumps([cascade_id, _step_key(step), event.data["item_type"]])
        event.data["source_id"] = "agy:" + hashlib.sha256(identity.encode()).hexdigest()
        response = await _post_event(client, session_id, event)
        if (
            require_reply_persistence
            and step.get("type") == _TYPE_PLANNER_RESPONSE
            and step.get("status") == _STATUS_DONE
            and event.data["item_type"] == "message"
            and (response is None or not response.is_success)
        ):
            raise _GoalDeliveryError("could not persist agy goal reply")

    if turn_active and (
        _is_turn_close_step(step, close_on_reply=close_on_reply)
        or (interrupted and _is_tool_step(step) and step.get("status") == _STATUS_CANCELED)
    ):
        turn_active = False
        # An ERROR planner closes the turn as FAILED, not a clean idle: a model /
        # safety-policy / rate-limit / provider-overload error must surface as a
        # failed turn (alongside the error item the mapper now emits), not a
        # silent empty success that looks identical to a normal reply (#6).
        close_status = (
            _STATUS_FAILED if _step_is_error_planner(step) and not interrupted else _STATUS_IDLE
        )
        await _post_event(client, session_id, _status_event(close_status, cancelled=interrupted))

    return turn_active


def _step_is_error_planner(step: dict[str, object]) -> bool:
    """
    Return whether a step is a PLANNER_RESPONSE that ended in ERROR.

    Used to close the turn as ``failed`` (not ``idle``) so a model/turn error is
    not mistaken for a clean empty reply.

    :param step: One RPC step dict.
    :returns: ``True`` for an ERROR-status planner step.
    """
    return step.get("type") == _TYPE_PLANNER_RESPONSE and step.get("status") == _STATUS_ERROR


def _maybe_handle_interaction(
    step: dict[str, object],
    *,
    key: _StepKey,
    cascade_id: str,
    state: _ReaderState,
    on_pending_interaction: OnPendingInteraction,
) -> None:
    """
    Spawn the bridge for a WAITING step's interaction OFF the reader loop.

    A non-WAITING step yields no interaction. A WAITING step is handed to the
    callback only the first time its ``(trajectory_id, step_index)`` is seen as
    pending, so a re-read of the same WAITING snapshot does not re-fire it.

    The callback (the Task 8 bridge) runs as a tracked background task rather than
    inline so the reader keeps streaming/mirroring while a human answers — the
    elicitation long-poll can last up to a day, and an inline ``await`` here would
    freeze the whole stream/poll loop for that duration (no deltas, no tool-output,
    no status edges, and the idle HTTP stream could be severed).

    SINGLE-IN-FLIGHT GUARD: at most one interaction task runs at a time. agy
    re-issues a timed-out WAITING step at a HIGHER ``step_index``; the in-flight
    ``bridge_interaction`` already owns those retries via its own freshest-WAITING
    re-read, so spawning a second task for a retry step would surface a duplicate
    elicitation and a competing delivery. Subsequent WAITING steps are skipped
    while a task is active; its done-callback then clears the slot AND re-scans the
    freshest steps (:func:`_resurface_pending_interaction`) so a genuinely-NEW gate
    deferred during that window — e.g. the next segment of a chained ``a && b``
    command, each gated separately — is surfaced even when no further stream frame
    will carry it (agy stays parked on that gate, emitting none) (#1472).

    The callback gets the SAME ``cascade_id`` + ``port`` (from ``state``) the
    reader discovered, so the bridge targets agy's live conversation without
    re-discovering (which could bind a recycled/foreign port).

    :param step: One new RPC step dict.
    :param key: The step's identity key (already computed by the caller).
    :param cascade_id: agy cascade id (equal to the conversation id) bound here.
    :param state: Per-run reader state — ``interacted`` (dedup) and the single
        ``interaction_task`` slot are mutated here; ``port`` is read.
    :param on_pending_interaction: Async callback for a distinct interaction.
    :returns: None.
    """
    pending = pending_interaction(step)
    if pending is None:
        return
    if key in state.interacted:
        return
    active = state.interaction_task
    if active is not None and not active.done():
        # An interaction is already being handled off-loop; its bridge owns agy's
        # WAITING-timeout retries, so don't double-fire on the retry step.
        return
    state.interacted.add(key)
    # Record the deterministic elicitation id this WAITING step surfaces, so that
    # if the step later leaves WAITING out-of-band (answered in the agy TUI, or
    # agy timed it out) :func:`_maybe_withdraw_interaction` can WITHDRAW the parked
    # web card (#1200, direction 2). ``agy_elicitation_id`` is lazily imported —
    # like ``bridge_interaction`` — so the reader stays importable from the
    # lightweight CLI process without eagerly pulling the server-route stack.
    from omnigent.harnesses.antigravity_native.interactions import agy_elicitation_id

    state.surfaced_elicitations[key] = agy_elicitation_id(
        cascade_id, pending["trajectory_id"], pending["step_index"]
    )

    async def _run_bridge() -> None:
        await on_pending_interaction(cascade_id, state.port, pending)

    def _clear_rescan(done: asyncio.Task[None]) -> None:
        state.interaction_rescans.discard(done)
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                _logger.warning(
                    "agy interaction re-scan task failed (cascade=%s): %r",
                    cascade_id,
                    exc,
                )

    def _clear_slot(completed: asyncio.Task[None]) -> None:
        if state.interaction_task is completed:
            state.interaction_task = None
        if completed.cancelled():
            # Reader teardown cancelled the bridge — the run is ending, so do NOT
            # spawn a re-scan (teardown drains these tasks; a fresh one would race it).
            return
        exc = completed.exception()
        if exc is not None:
            _logger.warning(
                "agy interaction bridge task failed (cascade=%s): %r",
                cascade_id,
                exc,
            )
        # Re-scan for a WAITING gate the single-in-flight guard deferred while this
        # bridge ran (e.g. the next segment of a chained ``a && b`` command). agy
        # emits no frame while parked on that gate, so without the re-scan it hangs.
        # ``state.interacted`` makes already-surfaced steps no-ops.
        rescan = asyncio.create_task(
            _resurface_pending_interaction(
                cascade_id=cascade_id,
                state=state,
                on_pending_interaction=on_pending_interaction,
            ),
            name="antigravity-interaction-rescan",
        )
        state.interaction_rescans.add(rescan)
        rescan.add_done_callback(_clear_rescan)

    task = asyncio.create_task(_run_bridge(), name="antigravity-interaction-bridge")
    state.interaction_task = task
    task.add_done_callback(_clear_slot)


async def _resurface_pending_interaction(
    *,
    cascade_id: str,
    state: _ReaderState,
    on_pending_interaction: OnPendingInteraction,
) -> None:
    """
    Re-surface a WAITING interaction the single-in-flight guard deferred.

    Scheduled by ``_clear_slot`` after a bridge finishes. Re-reads the freshest
    trajectory snapshot and re-dispatches every step through
    :func:`_maybe_handle_interaction`; ``state.interacted`` makes already-surfaced
    steps no-ops, so only the deferred gate fires. That gate spawns the next bridge,
    whose clear re-scans again, draining a chain of sequential gates one at a time.

    The snapshot read is retried up to :data:`_INTERACTION_RESCAN_POLL_ATTEMPTS` times
    because this is the sole backstop on the healthy-stream path (agy emits no frame
    while parked on the deferred gate; the poll loop is only the failure fallback).

    :param cascade_id: agy cascade id (equal to the conversation id).
    :param state: Per-run reader state.
    :param on_pending_interaction: Async callback for a distinct interaction.
    """
    steps: list[dict[str, object]] | None = None
    for attempt in range(_INTERACTION_RESCAN_POLL_ATTEMPTS):
        try:
            steps = await asyncio.to_thread(get_trajectory_steps, state.port, cascade_id)
            break
        except (httpx.HTTPError, ValueError) as exc:
            last = attempt == _INTERACTION_RESCAN_POLL_ATTEMPTS - 1
            _logger.warning(
                "agy interaction re-scan poll failed (cascade=%s, port=%s, attempt=%d/%d)%s: %r",
                cascade_id,
                state.port,
                attempt + 1,
                _INTERACTION_RESCAN_POLL_ATTEMPTS,
                "; giving up — the poll fallback or a later frame must catch the deferred gate"
                if last
                else "; retrying",
                exc,
            )
            if last:
                return
            await _sleep(_INTERACTION_RESCAN_POLL_BACKOFF_S)
    if steps is None:  # pragma: no cover - the loop returns on the last failure
        return
    for step in steps:
        _maybe_handle_interaction(
            step,
            key=_step_key(step),
            cascade_id=cascade_id,
            state=state,
            on_pending_interaction=on_pending_interaction,
        )


async def _maybe_withdraw_interaction(
    step: dict[str, object],
    *,
    key: _StepKey,
    client: httpx.AsyncClient,
    session_id: str,
    state: _ReaderState,
) -> None:
    """
    Withdraw a surfaced elicitation whose WAITING step left WAITING (#1200, dir 2).

    The inverse of :func:`_maybe_handle_interaction`. The reader publishes an
    elicitation when it first sees a WAITING permission/ask_question step; but a
    step can stop being WAITING without the WEB card being answered — the user
    types the answer directly in the agy TUI pane, or agy times out / auto-resolves
    the interaction. Without this, the parked web card LINGERS forever, showing
    "Respond to the pending request above to continue" while the agent has already
    moved on.

    So: when a step the reader previously surfaced is, on a later poll/frame, NO
    LONGER WAITING, POST ``external_elicitation_resolved`` for its elicitation id.
    Server-side this sets the parked future's ``resolved_elsewhere`` flag, which
    (a) clears the web card, and (b) makes any in-flight ``request_elicitation``
    long-poll return ``None`` — so a racing :func:`bridge_interaction` does NOT
    then deliver a stale verdict (the await short-circuits cleanly). Mirrors
    cursor-native's ``_post_external_elicitation_resolved``.

    Idempotency / no double-resolve: the entry is popped from
    ``surfaced_elicitations`` once the server has the withdraw, so it lands once per
    step; one the server could not take (a transport error or 5xx, e.g. mid-restart)
    keeps its entry and is retried on the next read. This is
    safe even when the step left WAITING because the WEB verdict resolved it (the
    bridge delivered): the server already consumed that parked future, so the
    withdraw finds none and merely tombstones the id (harmless) — it can never
    re-deliver, because the bridge's ``request_elicitation`` already returned the
    real verdict and the elicitation id is unique per ``step_index``.

    :param step: One RPC step dict (any status).
    :param key: The step's identity key (already computed by the caller).
    :param client: HTTP client for the Omnigent event POST.
    :param session_id: Omnigent conversation id whose card to withdraw.
    :param state: Per-run reader state — ``surfaced_elicitations`` is read/mutated.
    :returns: None.
    """
    elicitation_id = state.surfaced_elicitations.get(key)
    if elicitation_id is None:
        return
    # Still WAITING → the interaction is live; nothing to withdraw yet.
    if pending_interaction(step) is not None:
        return
    # Left WAITING out-of-band (or the web verdict already advanced it): withdraw the
    # card, keeping the entry when the server could not take it so the next read retries.
    if await _post_external_elicitation_resolved(client, session_id, elicitation_id):
        if state.surfaced_elicitations.get(key) == elicitation_id:
            state.surfaced_elicitations.pop(key)


async def _post_external_elicitation_resolved(
    client: httpx.AsyncClient,
    session_id: str,
    elicitation_id: str,
) -> bool:
    """
    Tell the server a surfaced agy elicitation was resolved/withdrawn out-of-band.

    POSTs ``external_elicitation_resolved`` so the parked web card clears and any
    in-flight ``request_elicitation`` long-poll returns ``None``. Best-effort: a
    transport error or a non-2xx is logged, never raised — a failed withdraw must
    not crash the reader loop. Mirrors cursor-native's
    ``_post_external_elicitation_resolved``.

    :param client: HTTP client for Omnigent event posts (the reader's client).
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param elicitation_id: The deterministic agy elicitation id to withdraw.
    :returns: ``False`` when it is worth retrying (a transport error, a 5xx, or a
        429); ``True`` once the server took it, or rejected it for good with a 4xx.
    """
    try:
        response = await client.post(
            f"/v1/sessions/{url_component(session_id)}/events",
            json={
                "type": _EXTERNAL_ELICITATION_RESOLVED,
                "data": {"elicitation_id": elicitation_id},
            },
        )
    except httpx.HTTPError:
        _logger.warning(
            "agy external_elicitation_resolved POST failed: session=%s elicitation_id=%s",
            session_id,
            elicitation_id,
            exc_info=True,
        )
        return False
    if response.status_code >= 500 or response.status_code == 429:
        _logger.warning(
            "agy external_elicitation_resolved not taken (status=%s): session=%s "
            "elicitation_id=%s",
            response.status_code,
            session_id,
            elicitation_id,
        )
        return False
    if response.status_code >= 400:
        _logger.warning(
            "agy external_elicitation_resolved rejected: session=%s elicitation_id=%s "
            "status=%s body=%s",
            session_id,
            elicitation_id,
            response.status_code,
            response.text[:512],
        )
        return True
    _logger.info(
        "agy withdrew a surfaced elicitation resolved out-of-band (TUI answer / "
        "timeout): session=%s elicitation_id=%s",
        session_id,
        elicitation_id,
    )
    return True


async def _maybe_emit_session_usage(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    state: _ReaderState,
) -> None:
    """
    Emit ``external_session_usage`` when a PLANNER_RESPONSE DONE carries usage.

    The server treats ``cumulative_input_tokens`` / ``cumulative_output_tokens``
    / ``cumulative_cache_read_input_tokens`` as SET semantics — the posted value
    IS the new session total, and the server prices the per-turn delta as
    (new − old). agy's ``step.metadata.modelUsage`` fields are PER-MODEL-CALL
    (not cumulative), so we accumulate them in ``state`` and emit the running
    totals. This matches codex's behaviour (``tokenUsage.total`` is a cumulative
    thread-wide counter, forwarded as SET values by
    :class:`~omnigent.harnesses.codex_native.forwarder._SessionUsageCoalescer`).

    NOTE: ``state.cumulative_*`` accumulators are zeroed at reader-run start; a
    T-G /clear rotation rebinds with a fresh ``_ReaderState`` (``supervise_reader``
    is re-entered), so the new session's cost badge starts from 0 automatically.

    De-dup is via ``state.seen``: this function is only called inside the
    ``key not in state.seen`` branch of :func:`_process_committed_step`, so
    a replay of the same DONE step (already in ``seen``) never reaches here.

    :param step: One RPC step dict (must be a PLANNER_RESPONSE DONE).
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id.
    :param state: Per-run trackers (accumulators + port + model_catalog).
    :returns: None.
    """
    per_call = _model_usage_from_step(step)
    if not per_call:
        return

    def _int_field(d: dict[str, object], key: str) -> int:
        """Return ``d[key]`` as an int, or 0 when absent / not an int."""
        val = d.get(key, 0)
        return val if isinstance(val, int) else 0

    # Accumulate per-call values into running session totals (SET semantics).
    state.cumulative_input_tokens += _int_field(per_call, "cumulative_input_tokens")
    state.cumulative_output_tokens += _int_field(per_call, "cumulative_output_tokens")
    state.cumulative_cache_read_input_tokens += _int_field(
        per_call, "cumulative_cache_read_input_tokens"
    )
    # Resolve the raw model enum through the agy catalog and post the
    # catalog-style id: the server prices and buckets usage by this string,
    # and agy's spaced, tiered display name matches no catalog entry.
    model_enum = per_call.get("model")
    model_id: str | None = None
    if isinstance(model_enum, str) and model_enum:
        catalog = await _ensure_catalog(state)
        model_id = _catalog_model_id(_resolve_display_name(model_enum, catalog))
        _logger.debug("agy usage model enum=%r priced as id=%r", model_enum, model_id)
    # Build the cumulative payload (SET-semantics running totals).
    payload: dict[str, object] = {}
    if state.cumulative_input_tokens > 0:
        payload["cumulative_input_tokens"] = state.cumulative_input_tokens
    if state.cumulative_output_tokens > 0:
        payload["cumulative_output_tokens"] = state.cumulative_output_tokens
    if state.cumulative_cache_read_input_tokens > 0:
        payload["cumulative_cache_read_input_tokens"] = state.cumulative_cache_read_input_tokens
    if model_id is not None:
        payload["model"] = model_id
    if not payload:
        return
    step_idx = _step_index(step) or 0
    await _post_event(
        client,
        session_id,
        OutboundEvent(
            event_type=_EXTERNAL_SESSION_USAGE,
            data=payload,
            step_index=step_idx,
        ),
    )


async def _maybe_emit_model_change(
    step: dict[str, object],
    *,
    client: httpx.AsyncClient,
    session_id: str,
    state: _ReaderState,
) -> None:
    """
    Emit ``external_model_change`` when a USER_INPUT step carries a new model enum.

    Tracks the per-run ``state.posted_model_enum`` baseline; emits only when the
    turn's requested model differs from the last-emitted enum (design §10.4).
    Effort is encoded in the model enum (no separate field), so one change event
    covers both. The catalog is fetched once per run and cached in ``state``.

    De-dup: this function is only called inside the ``key not in state.seen``
    branch, so a replayed USER_INPUT (already in ``seen``) never reaches here.
    The enum-vs-posted_enum comparison further deduplicates same-model turns.

    :param step: One RPC step dict (must be a USER_INPUT).
    :param client: HTTP client for Omnigent event posts.
    :param session_id: Omnigent conversation id.
    :param state: Per-run trackers (posted_model_enum + model_catalog + port).
    :returns: None.
    """
    model_enum = _requested_model_enum_from_step(step)
    if model_enum is None:
        return
    if model_enum == state.posted_model_enum:
        return
    catalog = await _ensure_catalog(state)
    display_name = _resolve_display_name(model_enum, catalog)
    step_idx = _step_index(step) or 0
    await _post_event(
        client,
        session_id,
        OutboundEvent(
            event_type=_EXTERNAL_MODEL_CHANGE,
            data={"model": display_name},
            step_index=step_idx,
        ),
    )
    state.posted_model_enum = model_enum


async def _ensure_catalog(state: _ReaderState) -> dict[str, object]:
    """
    Return the cached ``GetAvailableModels`` catalog, fetching it when needed.

    Fetched at most once per reader run; stored in ``state.model_catalog``.
    Falls back to an empty dict on error so a catalog failure never kills the
    telemetry path (the display-name resolver falls back to the raw enum).

    :param state: Per-run shared trackers.
    :returns: The catalog dict (possibly empty on fetch failure).
    """
    if state.model_catalog is not None:
        return state.model_catalog
    try:
        catalog = await asyncio.to_thread(get_available_models, state.port)
    except Exception:
        _logger.warning(
            "agy RPC reader: GetAvailableModels failed; "
            "model display names will fall back to raw enums",
            exc_info=True,
        )
        catalog = {}
    state.model_catalog = catalog
    return catalog


# ── Shared reader wiring (elicitation bridge + supervise_reader spawn) ────────
#
# The runner's host-spawned web path and the CLI's ``omnigent antigravity``
# attach fallback both run the SAME thing once agy is live: an Omnigent HTTP
# client, a ``supervise_reader`` loop, and an ``on_pending_interaction`` callback
# wired to the Task 8 interaction bridge (real-time elicitation over the Task 9
# hook + RPC step reads + the default deliver). This wiring lives here so the two
# callers share one definition instead of duplicating the bridge/elicitation
# plumbing. (The retired transcript forwarder used a post-hoc policy audit instead
# of real-time elicitation; that audit is gone — agy exposes no firing PreToolUse
# hook, so a tool cannot be blocked before it runs, and the live elicitation card
# is the honest enforcement surface.)


async def _agy_elicitation_retry_sleep(seconds: float) -> None:
    """
    Indirection over :func:`asyncio.sleep` for the agy elicitation re-POST
    backoff, so tests can stub it without clobbering the process-global
    ``asyncio.sleep``. Mirrors
    :func:`omnigent.harnesses.codex_native.forwarder._elicitation_retry_sleep`.

    :param seconds: Seconds to sleep, e.g. ``1.0``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


async def _post_agy_elicitation_request(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    elicitation_id: str,
    params: ElicitationRequestParams,
) -> httpx.Response | None:
    """
    POST one agy elicitation to the Omnigent hook, re-POSTing across severed
    long-polls.

    Mirrors :func:`omnigent.harnesses.codex_native.forwarder._post_codex_elicitation_request`:
    the hook is a long-poll request/reply that blocks on a human, so a single
    failed POST must not abandon the prompt. The elicitation id is deterministic
    per ``(cascade_id, trajectory_id, step_index)`` (built by
    :func:`omnigent.harnesses.antigravity_native.interactions.agy_elicitation_id`), so a
    re-POST of the same body re-parks the SAME elicitation server-side (keeping
    the approval card alive) and can collect a verdict that landed between
    attempts. Transport errors and 5xx responses are retried within the
    ``_AGY_ELICITATION_REQUEST_TIMEOUT_SECONDS`` budget; 2xx and 4xx are final.

    :param client: HTTP client for Omnigent hook posts (the reader's client).
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Deterministic agy elicitation id, e.g.
        ``"elicit_agy_<digest>"``.
    :param params: The web-renderable elicitation params.
    :returns: The final hook response, or ``None`` when the retry budget ran
        out — the caller surfaces no verdict (agy's own WAITING timeout reclaims
        the step).
    """
    url = f"/v1/sessions/{url_component(session_id)}/hooks/antigravity-elicitation-request"
    body: dict[str, object] = {
        "elicitation_id": elicitation_id,
        "params": params.model_dump(),
    }
    timeout = httpx.Timeout(
        _AGY_ELICITATION_REQUEST_TIMEOUT_SECONDS,
        connect=_AGY_ELICITATION_CONNECT_TIMEOUT_SECONDS,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _AGY_ELICITATION_REQUEST_TIMEOUT_SECONDS
    backoff_s = _AGY_ELICITATION_RETRY_INITIAL_BACKOFF_SECONDS
    while True:
        response: httpx.Response | None = None
        try:
            response = await client.post(url, json=body, timeout=timeout)
        except httpx.HTTPError:
            _logger.warning(
                "Antigravity elicitation hook POST failed; retrying: elicitation_id=%s",
                elicitation_id,
                exc_info=True,
            )
        if response is not None and response.status_code < 500:
            return response
        if response is not None:
            # 5xx = proxy gateway error on a severed long-poll, or a restarting
            # server — the verdict may still be pending, so re-POST.
            _logger.warning(
                "Antigravity elicitation hook returned %s; retrying: elicitation_id=%s",
                response.status_code,
                elicitation_id,
            )
        if loop.time() + backoff_s >= deadline:
            _logger.warning(
                "Antigravity elicitation hook retry budget exhausted: elicitation_id=%s",
                elicitation_id,
            )
            return None
        await _agy_elicitation_retry_sleep(backoff_s)
        backoff_s = min(backoff_s * 2, _AGY_ELICITATION_RETRY_MAX_BACKOFF_SECONDS)


async def _request_agy_elicitation(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    elicitation_id: str,
    params: ElicitationRequestParams,
    parent_session_id: str | None = None,
) -> ElicitationResult | None:
    """
    Production ``request_elicitation`` for the agy interaction bridge.

    Publishes the elicitation under ``elicitation_id`` via the Task 9 hook
    (``POST /v1/sessions/{id}/hooks/antigravity-elicitation-request``) and
    long-poll-awaits the human verdict. Mirrors codex's
    ``_codex_elicitation_hook_result`` body handling:

    * a 2xx with a body → parse it as :class:`ElicitationResult`;
    * a 2xx with an EMPTY body → ``None`` (the server timed out / saw the
      upstream disconnect — agy's own WAITING timeout reclaims the step);
    * a 4xx, an exhausted-retry ``None`` response, or a non-JSON / non-object
      body → ``None`` (logged; no verdict delivered).

    :param client: HTTP client for Omnigent hook posts (the reader's client).
    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param elicitation_id: Deterministic agy elicitation id.
    :param params: The web-renderable elicitation params.
    :param parent_session_id: The parent of a sub-agent ``session_id``, logged with
        a rejection so the waiting child can be traced; ``None`` otherwise.
    :returns: The parsed :class:`ElicitationResult`, or ``None`` on
        timeout / rejection / malformed body.
    """
    response = await _post_agy_elicitation_request(
        client,
        session_id,
        elicitation_id=elicitation_id,
        params=params,
    )
    if response is None:
        return None
    if response.status_code >= 400:
        _logger.warning(
            "Antigravity elicitation hook rejected request (likely a misconfigured "
            "elicitation hook — a 4xx is a client/config error, not transient): "
            "status=%s session=%s parent_session=%s elicitation_id=%s body=%s",
            response.status_code,
            session_id,
            parent_session_id,
            elicitation_id,
            response.text[:512],
        )
        return None
    if not response.content:
        _logger.info(
            "Antigravity elicitation hook returned empty body; no verdict: elicitation_id=%s",
            elicitation_id,
        )
        return None
    try:
        return ElicitationResult.model_validate(response.json())
    except ValueError:
        _logger.warning(
            "Antigravity elicitation hook returned a non-ElicitationResult body: "
            "elicitation_id=%s body=%s",
            elicitation_id,
            response.text[:512],
        )
        return None


# ── Task T-G: /clear-rotation session rotation ───────────────────────────────
#
# A TUI ``/clear`` mints a NEW agy root cascade ON THE SAME live agy process and
# leaves the bound one idle. The reader detects it via ``GetAllCascadeTrajectories``
# (see :func:`_detect_rotated_cascade`) and then must move Omnigent ownership onto a
# fresh conversation bound to the NEW cascade — otherwise web turns keep targeting
# the old (now-dead) conversation and streaming appears to end. This mirrors the
# claude forwarder's ``_create_clear_replacement_session`` session-rotation
# sequence: agy, like claude, is a SINGLE long-lived process hosting many cascades,
# so the rotation TRANSFERS the existing terminal onto the replacement session
# (it does NOT re-spawn agy) and inherits the OLD session's bridge-id label (so the
# replacement resolves to the SAME ``bridge_dir`` the reader is already using — agy's
# bridge_dir is keyed off the launcher's bridge-id, not the session id), then
# rewrites bridge state with the new conversation id so the reader rebinds.
#
# THE LOOP BUG this fixes (found by live e2e): the prior implementation also PATCHed
# the replacement session's ``external_session_id=new_cascade``. But POST
# /v1/sessions for an antigravity-native session makes the runner auto-cold-start a
# brand-new agy (``_auto_create_antigravity_terminal`` fired for EVERY such session),
# which minted its OWN cascade AND set the new session's external_session_id; the
# rotation's external_session_id PATCH then hit that already-set, set-once-immutable
# field → 400 → rotation aborted, but the cold-start had already rebound the reader
# to its fresh cascade → the detector re-fired → an infinite session-spawn loop. The
# fix: drop the external_session_id PATCH from the rotation sequence (the caller
# records it, best-effort, only after the rotation has committed) AND gate
# the runner's antigravity auto-create on an inbound-transfer check (mirroring
# claude's ``_terminal_inbound`` guard) so the cold-start is skipped for a rotation
# target and the existing agy is transferred instead.

# Deterministic agy terminal resource id (matches
# ``antigravity_native._TERMINAL_NAME`` / ``_TERMINAL_SESSION_KEY``). Single
# terminal per agy session ("main"), transferred old→new on rotation so the live
# tmux pane keeps running under the new conversation. Built from the lightweight
# ``session_resources`` helper (as the codex forwarder does) rather than importing
# the heavy ``antigravity_native`` runner module into the reader.
_AGY_TERMINAL_RESOURCE_ID = terminal_resource_id("antigravity", "main")


async def _fetch_session_snapshot(client: httpx.AsyncClient, session_id: str) -> dict[str, object]:
    """
    Fetch an Omnigent session snapshot for agy ``/clear`` rotation.

    Mirrors :func:`omnigent.harnesses.codex_native.forwarder._fetch_session_snapshot`: the
    rotation needs the old session's ``agent_id`` (required to create the
    replacement), ``runner_id`` (to re-bind it to the same runner), and ``labels``
    (to inherit the bridge-id so the new session resolves to the same bridge_dir).

    :param client: Omnigent HTTP client (the reader's client).
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: Decoded JSON session snapshot.
    :raises httpx.HTTPStatusError: If Omnigent rejects the request.
    :raises RuntimeError: If the response body is not a JSON object.
    """
    resp = await client.get(f"/v1/sessions/{url_component(session_id)}")
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("Antigravity session snapshot response was not an object")
    return payload


def _adopt_cascade_in_place(bridge_dir: Path, session_id: str, new_cascade_id: str) -> None:
    """
    Rebind the reader to a newly-minted cascade WITHOUT forking the session.

    The cold-start ``StartCascade`` cascade is a headless placeholder the agy TUI
    never displays; the agy TUI mints its OWN cascade on the first typed turn
    (web turns are typed into the TUI — see
    :meth:`omnigent.inner.antigravity_native_executor.AntigravityNativeExecutor._deliver`).
    The first transition off a never-used bound cascade is therefore the
    conversation STARTING, not a ``/clear`` — so adopt the new cascade in the
    SAME Omnigent session by rewriting bridge state's conversation id (the reader
    rebinds to it on the next :func:`supervise_reader` loop). No new session, no
    terminal transfer — the user's current session simply starts mirroring the
    turn they sent, instead of being stranded empty while a forked session fills.

    A genuine ``/clear`` (the bound cascade HAD committed turns) still forks a
    replacement session via :func:`_rotate_session_for_cascade`.

    :param bridge_dir: The agy bridge directory the reader is using.
    :param session_id: The Omnigent session to keep mirroring into.
    :param new_cascade_id: agy's freshly TUI-minted cascade/conversation id.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=new_cascade_id,
        ),
    )
    _logger.info(
        "agy reader adopted the first TUI-minted cascade in place (no fork): "
        "session=%s new_cascade=%s",
        session_id,
        new_cascade_id,
    )


async def _record_external_session_id(
    client: httpx.AsyncClient, session_id: str, cascade_id: str
) -> None:
    """
    Best-effort record the agy cascade id as the session's ``external_session_id``.

    So a later ``omnigent antigravity --resume`` / omnigent server restart
    relaunches agy with ``--conversation <cascade_id>`` and continues THIS
    conversation. Called on first-cascade adoption with the TUI-minted cascade,
    and after a ``/clear`` rotation with the replacement session's cascade.

    The cold-start no longer records its headless ``StartCascade`` phantom (which
    the agy TUI never displays) — that was the data-loss bug: a resume launched
    ``--conversation <phantom>`` and loaded an EMPTY conversation, silently losing
    the entire chat. ``external_session_id`` is set-once in the store; an overwrite
    attempt (e.g. a second adoption) returns 400 and is logged, not raised — the
    chat mirror does not depend on it.

    :param client: The reader's Omnigent HTTP client.
    :param session_id: Omnigent conversation id to record onto.
    :param cascade_id: agy's adopted (TUI-minted) cascade/conversation id.
    """
    try:
        resp = await client.patch(
            f"/v1/sessions/{url_component(session_id)}",
            json={"external_session_id": cascade_id},
        )
    except httpx.HTTPError:
        _logger.warning(
            "agy adopt: failed to record external_session_id=%s on session %s; "
            "a later --resume will cold-start fresh.",
            cascade_id,
            session_id,
            exc_info=True,
        )
        return
    if resp.status_code >= 400:
        _logger.info(
            "agy adopt: external_session_id PATCH returned %s (likely already set); "
            "session=%s cascade=%s",
            resp.status_code,
            session_id,
            cascade_id,
        )


async def _rotate_session_for_cascade(
    *,
    client: httpx.AsyncClient,
    old_session_id: str,
    new_cascade_id: str,
    bridge_dir: Path,
) -> str | None:
    """
    Create + activate a replacement Omnigent session bound to a new agy cascade.

    The Task T-G rotation effect: after a TUI ``/clear`` mints ``new_cascade_id`` on
    the SAME live agy process, this moves Omnigent ownership onto a fresh
    conversation bound to that cascade, MIRRORING claude's
    ``_create_clear_replacement_session`` (verified against
    ``omnigent/claude_native_forwarder.py``). agy — like claude — is ONE long-lived
    process hosting multiple cascades; a ``/clear`` mints a new cascade on that same
    process, so the rotation TRANSFERS the existing terminal onto the new session
    (it does NOT re-spawn agy) and rewrites bridge state so the reader rebinds to the
    new cascade on the SAME process:

    1. GET the old session snapshot (``agent_id`` / ``runner_id`` / ``labels``).
    2. POST ``/v1/sessions`` with the old ``agent_id``, title, project + inherited ``labels`` — the
       labels carry agy's bridge-id (:data:`ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY`),
       so the NEW session resolves to the SAME ``bridge_dir`` the reader uses (agy's
       bridge_dir is keyed off the launcher's bridge-id, NOT the session id — so we
       inherit the old label, exactly as claude carries its ``BRIDGE_ID_LABEL_KEY``).
    3. PATCH the new session's ``runner_id`` to the old runner (so the same runner
       owns it), when the old session had one.
    4. POST the terminal ``/transfer`` to move the live agy tmux pane old→new (the
       pane — the SAME agy process — keeps running under the new conversation).
       NO ``external_session_id`` PATCH is made here: a rejected PATCH would abort
       the rotation. (The old code PATCHed it, which 400'd on the auto-cold-started
       session's already-set, set-once-immutable field and looped the rotation —
       see the module header.) The caller records it, best-effort, once the
       rotation has committed, so a later cold relaunch resumes the new cascade.
    5. Rewrite agy bridge state in ``bridge_dir`` with the new session id + new
       conversation id (the reader re-reads this on rebind to bind the new cascade).
    6. PATCH the old session's ``runner_id`` to ``""`` to release it (best-effort;
       a failure is logged, not raised — the new session is already live).
    7. POST the shared ``/clear`` supersession notice to the OLD conversation
       (best-effort), so its web view stops spinning and follows the new chat.

    Best-effort: ANY failure (snapshot, create, bind, transfer, state write) is
    logged at WARNING and yields ``None``, and the caller keeps serving the OLD
    binding rather than crashing or losing the reader. The bridge-state rewrite is
    performed only AFTER the new session is created and bound, so a mid-sequence
    failure never leaves bridge state pointing at a session that does not exist —
    and, mirroring claude, it lands AFTER the transfer so the runner's auto-create
    guard still sees the OLD session owning the terminal while the new session binds
    (see :func:`omnigent.runner.app._antigravity_native_terminal_arrives_via_transfer`).

    :param client: Omnigent HTTP client (the reader's client).
    :param old_session_id: The Omnigent session being rotated away from.
    :param new_cascade_id: agy's freshly ``/clear``-minted cascade/conversation id.
    :param bridge_dir: The agy bridge directory the reader is using (rewritten in
        place so the new session shares it).
    :returns: The new Omnigent session id on success, or ``None`` on any failure
        (the caller then stays on the old binding).
    """
    try:
        old = await _fetch_session_snapshot(client, old_session_id)
        agent_id = old.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise RuntimeError(f"session {old_session_id!r} has no agent_id")
        runner_id = old.get("runner_id")
        raw_labels = old.get("labels")
        labels = (
            {str(key): str(value) for key, value in raw_labels.items()}
            if isinstance(raw_labels, dict)
            else {}
        )
        # Inherit the old session's bridge-id so the new session resolves to the
        # SAME bridge_dir; only fall back to stamping the old session id when the
        # label is somehow absent (keeps a deterministic, non-empty bridge id).
        if ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY not in labels:
            labels[ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY] = old_session_id

        create_body = clear_replacement_create_body(old, agent_id=agent_id, labels=labels)
        create_resp = await client.post("/v1/sessions", json=create_body)
        if (unfiled_body := unfiled_clear_replacement_body(create_body, create_resp)) is not None:
            create_resp = await client.post("/v1/sessions", json=unfiled_body)
        create_resp.raise_for_status()
        created = create_resp.json()
        new_session_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(new_session_id, str) or not new_session_id:
            raise RuntimeError("Antigravity session replacement response did not include id")

        if isinstance(runner_id, str) and runner_id:
            bind_resp = await client.patch(
                f"/v1/sessions/{url_component(new_session_id)}",
                json={"runner_id": runner_id},
            )
            bind_resp.raise_for_status()

        transfer_resp = await client.post(
            (
                f"/v1/sessions/{url_component(old_session_id)}"
                f"/resources/terminals/{url_component(_AGY_TERMINAL_RESOURCE_ID)}/transfer"
            ),
            json={"target_session_id": new_session_id},
        )
        transfer_resp.raise_for_status()
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        _logger.warning(
            "agy /clear rotation failed to create the replacement session; staying on "
            "the old binding (old_session=%s new_cascade=%s): %r",
            old_session_id,
            new_cascade_id,
            exc,
        )
        return None

    # The new session is live + bound; commit bridge state so the reader's rebind
    # discovers the new cascade. Done last so a mid-sequence failure above never
    # points bridge state at a half-created session.
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id=new_session_id,
            conversation_id=new_cascade_id,
        ),
    )

    # Release the old session's runner binding (best-effort): the new session is
    # already serving, so a failure here is logged, not raised.
    try:
        clear_resp = await client.patch(
            f"/v1/sessions/{url_component(old_session_id)}",
            json={"runner_id": ""},
        )
        if clear_resp.status_code >= 400:
            _logger.warning(
                "agy /clear rotation: failed to release old runner binding; "
                "old_session=%s new_session=%s status=%s body=%s",
                old_session_id,
                new_session_id,
                clear_resp.status_code,
                clear_resp.text,
            )
    except httpx.HTTPError:
        _logger.warning(
            "agy /clear rotation: error releasing old runner binding; "
            "old_session=%s new_session=%s",
            old_session_id,
            new_session_id,
            exc_info=True,
        )

    await post_clear_supersession(
        client,
        old_session_id=old_session_id,
        new_session_id=new_session_id,
        agent_name=_AGENT_NAME,
    )

    _logger.info(
        "agy reader rotated Omnigent session after /clear: old_session=%s new_session=%s "
        "new_cascade=%s",
        old_session_id,
        new_session_id,
        new_cascade_id,
    )
    return new_session_id


async def run_reader_with_bridge(
    *,
    base_url: str,
    headers: dict[str, str],
    auth: httpx.Auth | None,
    session_id: str,
    bridge_dir: Path,
) -> None:
    """
    Run the agy RPC streaming reader + interaction bridge for one session.

    The single, shared read-path entry point used by BOTH host-spawned (runner)
    and CLI-fallback launches. It owns the long-lived Omnigent HTTP client (the
    reader takes a client but does NOT own its lifecycle) and runs
    :func:`supervise_reader`, wiring its ``on_pending_interaction`` callback to the
    Task 8 interaction bridge:

    * ``request_elicitation`` → :func:`_request_agy_elicitation` (POSTs the Task 9
      ``antigravity-elicitation-request`` hook and long-poll-awaits the human),
      mirroring codex's ``_handle_codex_elicitation_request``;
    * ``get_steps`` → ``get_trajectory_steps(port, cascade_id)`` offloaded to a
      worker thread (the RPC is synchronous);
    * ``deliver`` → the bridge default (``handle_user_interaction`` in a thread).

    The reader discovers the cascade id + connect-RPC port and hands BOTH to the
    callback, so the bridge targets agy's live conversation without
    re-discovering (which could bind a recycled/foreign port).

    Task T-G ``/clear`` rotation: this LOOPS. :func:`supervise_reader` returns the
    new cascade id when it detects a TUI ``/clear`` (via
    :func:`_watch_for_rotation`); this then rotates the Omnigent session onto a
    fresh conversation bound to the new cascade (:func:`_rotate_session_for_cascade`,
    which rewrites bridge state in ``bridge_dir``) and re-enters
    :func:`supervise_reader` — which rediscovers the new cascade from the same
    ``bridge_dir`` with a fresh :class:`_ReaderState`. If the session rotation
    FAILS, the old binding is kept (the failed cascade is added to ``skip``) so the
    reader keeps serving rather than being lost; if rotation succeeds, ``session_id``
    advances so the interaction-bridge elicitation hook targets the new session.
    The loop ends only when ``supervise_reader`` returns ``None`` (the reader was
    cancelled / its bounded ``stop`` fired).

    :param base_url: Omnigent server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :param headers: Auth headers for the Omnigent client (best-effort static
        bearer; ``auth`` carries any refresh-capable flow).
    :param auth: Refresh-capable httpx auth flow, or ``None`` when unauthenticated
        (the local-server runner path and the CLI attach fallback, which have no
        token to refresh — the bearer in ``headers``, if any, is used as-is).
    :param session_id: Omnigent conversation id to mirror into, e.g.
        ``"conv_abc123"``.
    :param bridge_dir: Native Antigravity bridge directory for this session.
    :returns: None. Runs until cancelled.
    """
    # Lazy import: the interaction bridge pulls server-route handlers; keeping it
    # out of module import keeps the reader importable from the lightweight CLI
    # process without eagerly loading the server stack.
    from omnigent.harnesses.antigravity_native.interactions import (
        bridge_interaction,
        tui_injector_for,
    )

    # Mutable current session id: rotation advances it, and the elicitation hook
    # closure below reads it through this holder so a post-rotation interaction
    # POSTs to the NEW session (a closure over the bare ``session_id`` argument
    # would keep targeting the rotated-away session).
    current = {"session_id": session_id}

    from omnigent.cli_auth import open_server_client

    async with open_server_client(
        base_url,
        headers=headers,
        auth=auth,
        timeout=httpx.Timeout(_READER_CLIENT_TIMEOUT_SECONDS),
    ) as client:

        async def _drive_bridge(
            cascade_id: str,
            port: int,
            pending: PendingInteraction,
            *,
            session_id: str,
            parent_session_id: str | None,
            on_card: OnCard | None,
            inject_tui: Callable[[list[str]], Awaitable[None]] | None,
        ) -> None:
            """Drive the interaction bridge for one WAITING interaction."""

            async def _request_elicitation(
                eid: str, params: ElicitationRequestParams
            ) -> ElicitationResult | None:
                return await _request_agy_elicitation(
                    client,
                    session_id,
                    elicitation_id=eid,
                    params=params,
                    parent_session_id=parent_session_id,
                )

            async def _get_steps() -> list[dict[str, object]]:
                return await asyncio.to_thread(get_trajectory_steps, port, cascade_id)

            await bridge_interaction(
                cascade_id,
                pending,
                port=port,
                get_steps=_get_steps,
                request_elicitation=_request_elicitation,
                inject_tui=inject_tui,
                on_card=on_card,
            )

        async def _on_pending(cascade_id: str, port: int, pending: PendingInteraction) -> None:
            await _drive_bridge(
                cascade_id,
                port,
                pending,
                session_id=current["session_id"],
                parent_session_id=None,
                on_card=None,
                # Bind the injector to THIS reader's bridge dir. The default
                # resolves it from the harness spawn env, which the runner process
                # hosting this reader does not carry — that failed every web
                # approval and left agy's own prompt open in the pane.
                inject_tui=tui_injector_for(bridge_dir),
            )

        def _subagent_interactions(
            child_session_id: str, parent_session_id: str | None, on_card: OnCard
        ) -> OnPendingInteraction:
            async def _on_child_pending(
                cascade_id: str, port: int, pending: PendingInteraction
            ) -> None:
                # Only the child session hosts the card: a Reject in the parent's would
                # stop the parent's turn. The only pane is the parent's, so answer over RPC.
                await _drive_bridge(
                    cascade_id,
                    port,
                    pending,
                    session_id=child_session_id,
                    parent_session_id=parent_session_id,
                    on_card=on_card,
                    inject_tui=None,
                )

            return _on_child_pending

        # Cascades a prior rotation attempt failed to bind — the detector skips them
        # so a persistent rotation failure does not hot-loop detect→fail→detect.
        failed_rotations: set[str] = set()
        while True:
            committed_steps_out: list[int] = []
            new_cascade_id = await supervise_reader(
                bridge_dir,
                current["session_id"],
                client=client,
                on_pending_interaction=_on_pending,
                skip_cascade_ids=frozenset(failed_rotations),
                committed_steps_out=committed_steps_out,
                subagent_interactions=_subagent_interactions,
            )
            if new_cascade_id is None:
                # The reader body ended on its own (cancelled / bounded stop): done.
                return
            bound_committed_turns = committed_steps_out[0] if committed_steps_out else 0
            if bound_committed_turns == 0:
                # FIRST-CASCADE ADOPTION (not a /clear): the bound cascade was the
                # cold-start StartCascade phantom (or any binding that never
                # committed a turn), and the agy TUI minted its OWN cascade on the
                # first typed turn. Adopt that cascade in the SAME Omnigent session
                # so the user's current session starts mirroring — forking here
                # would strand the current session empty while the turn filled a
                # new one (the web/mobile UI watches the current session). The agy
                # TUI and the web mirror then share ONE cascade (#1156/#1158).
                _adopt_cascade_in_place(bridge_dir, current["session_id"], new_cascade_id)
                # Record the adopted (TUI-minted) cascade as the session's
                # external_session_id so a later --resume / omnigent server
                # restart relaunches agy with --conversation <this cascade> and
                # continues THIS conversation — NOT the headless cold-start
                # StartCascade phantom the cold-start used to record, which a
                # resume loaded as an EMPTY conversation (the whole chat silently
                # vanished). external_session_id is set-once; the cold-start no
                # longer records the phantom, so this first adoption sets it.
                await _record_external_session_id(client, current["session_id"], new_cascade_id)
                continue
            # GENUINE /clear (the bound cascade HAD turns): move Omnigent ownership
            # onto a fresh conversation bound to the new cascade, then rebind by
            # re-entering supervise_reader (which rediscovers from bridge state).
            new_session_id = await _rotate_session_for_cascade(
                client=client,
                old_session_id=current["session_id"],
                new_cascade_id=new_cascade_id,
                bridge_dir=bridge_dir,
            )
            if new_session_id is None:
                # Rotation failed — keep serving the old binding, but never re-fire
                # on this same cascade (it would just fail again every few seconds).
                failed_rotations.add(new_cascade_id)
                continue
            # A cold relaunch of the replacement session (idle reap, runner restart,
            # --resume) resumes agy only from external_session_id.
            await _record_external_session_id(client, new_session_id, new_cascade_id)
            current["session_id"] = new_session_id
