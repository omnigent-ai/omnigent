"""Background transcript forwarding for native Claude Code sessions."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast, override

import httpx

from omnigent.debug_logging import debug_event
from omnigent.entities.conversation import USER_SESSION_TITLE_MAX_CHARS, external_item_id
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.errors import ErrorCode
from omnigent.harnesses.claude_native.bridge import (
    AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE,
    BRIDGE_ID_LABEL_KEY,
    OBSERVER_HOOK_STDERR_FILE,
    TRANSCRIPT_TIMESTAMP_RESOLUTION_S,
    ApiRetry,
    BtwOverlay,
    ClaudeHookRecord,
    ClaudeMessageDelta,
    ClaudeTranscriptItem,
    HookReadResult,
    PaneSignals,
    ResumeCostBaseline,
    TranscriptCostTally,
    TranscriptReadResult,
    _display_text,
    _JsonlReadResult,
    _read_complete_jsonl_records,
    _transcript_items_from_entry,
    _transcript_timestamp,
    contained_transcript_path,
    inject_interrupt,
    open_transcript,
    read_active_session_id,
    read_bridge_id,
    read_claude_context_state,
    read_claude_session_id,
    read_hook_events_from_offset,
    read_hook_events_since_with_position,
    read_message_deltas_from_offset,
    read_pane_signals,
    read_resume_cost_baseline,
    read_seen_claude_session_ids,
    read_transcript_items_from_offset,
    read_transcript_items_since_with_position,
    read_transcript_path,
    sandboxed_transcript_root,
    stat_transcript,
    stop_hook_feedback_cancels,
    tally_transcript_cost,
    transcript_has_forked_from_marker,
    transcript_has_recent_local_command,
    transcript_read_cycle,
    url_component,
    write_active_session_id,
    write_resume_cost_baseline,
)
from omnigent.harnesses.claude_native.compaction_snapshot import (
    compaction_snapshot_message,
    compaction_summary_boundary,
    preserved_compaction_snapshot,
    read_transcript_records,
)
from omnigent.harnesses.claude_native.diagnostics import ClaudeDebugLogFollower
from omnigent.harnesses.claude_native.input_completion import ClaudeInputBoundaries
from omnigent.harnesses.claude_native.message_display_hook import MESSAGE_DELTAS_FILE
from omnigent.harnesses.claude_native.rewind import (
    AbandonedPrompt,
    RewindMark,
    RewindPoint,
    examined_end,
    find_branched_prompt,
)
from omnigent.harnesses.claude_native.status import sync_raw_status_context
from omnigent.inner.hook_scripts.subagent_router import AGENT_TOOL_NAMES
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.native._native_post_delivery import (
    append_dead_letter,
    post_external_session_status,
    post_may_have_been_delivered,
)
from omnigent.native._native_supersession import (
    REWIND_LINK_TEXT,
    REWIND_OUTCOME,
    clear_replacement_create_body,
    unfiled_clear_replacement_body,
)
from omnigent.native._native_supersession import (
    post_clear_supersession as _post_clear_supersession,
)
from omnigent.native.failure_telemetry import (
    FailureContext,
    failure_log_attributes,
    native_failure_id,
    normalize_failure_context,
)
from omnigent.native.input_completion import armed, observe
from omnigent.process_logging import harness_stderr_capture_enabled
from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher
from omnigent.runtime.tool_output import cap_tool_output
from omnigent.session_event_batch import (
    MAX_SESSION_EVENT_BATCH_EVENTS,
    encode_session_event_batch,
)
from omnigent.util.http_retry import RateLimitGate, retry_wait_seconds, wait_out_rate_limits
from omnigent.util.reasoning_effort import CLAUDE_EFFORTS, EFFORT_CLEAR_VALUES
from omnigent.version import VERSION

if TYPE_CHECKING:
    from claude_agent_sdk import SessionMessage

_FORWARDER_STATE_FILE = "transcript_forwarder.json"
_HOOK_STATE_FILE = "hook_forwarder.json"
_SUBAGENT_STATE_FILE = "subagent_forwarder.json"
# This forwarder process's run. A start given up after its retry budget stays parked for the
# run only, so the next run, after a restart, tries it again.
_FORWARDER_RUN_ID = os.urandom(8).hex()
_DELTA_STATE_FILE = "message_deltas_forwarder.json"
_COMPACTION_STATE_FILE = "compaction_forwarder.json"
_HOOKS_FILE = "hooks.jsonl"
_INVOCATION_SETTINGS_FILE = "claude-settings.json"

# Keep child-history requests below the server's 10 MiB API ceiling to bound
# per-request latency and retry cost while still accommodating large events.
MAX_SUBAGENT_EVENT_BATCH_BYTES = 5 * 1024 * 1024
# Keep preview batches small so live text does not monopolize the server.
_MAX_DELTA_BATCH_EVENTS = 32
_MAX_DELTA_BATCH_BYTES = 256 * 1024
_TRUNCATABLE_SUBAGENT_FIELDS = frozenset(
    {"arguments", "content", "input", "output", "stderr", "stdout", "text"}
)

# Cap on the ``persisted_seqs`` history kept in the durable compaction
# state. Each entry is one completed compaction boundary; a session sees
# a handful over its lifetime, so a small bound is ample while still
# surviving a cursor rewind that re-reads an already-persisted summary.
_MAX_PERSISTED_COMPACTION_SEQS = 16
_COMPACTION_SNAPSHOT_MAX_FAILURES = 8


class _CompactionSnapshotError(ValueError):
    """A retryable failure while reading or reconstructing a local snapshot."""


class _CompactionItemsReadError(httpx.HTTPError):
    """An HTTP failure from the pre-POST latest-item lookup."""

    def __init__(self, cause: httpx.HTTPError) -> None:
        super().__init__(str(cause))
        self.cause = cause


# Cap on the in-memory ``(message_id, index)`` dedupe ring for streamed
# deltas. The byte offset already prevents re-reading on the normal
# path; this guards the rare truncation/rewind case where the deltas
# file is reset and the reader restarts from 0. Generous because one
# prose answer can be hundreds of chunks.
_MAX_SEEN_DELTA_KEYS = 5000

# Seconds without transcript activity before reporting an idle observation.
# This heuristic does not establish that the sub-agent has completed.
_SUBAGENT_IDLE_THRESHOLD_S = 5.0
# The gap allowed while the child's turn is still open (a tool runs or the model
# is responding), so a long step doesn't flip it idle and back. Matches Claude's
# longest Bash timeout, so a child that stops mid-tool still settles.
_SUBAGENT_MID_TURN_IDLE_THRESHOLD_S = 600.0
# Claude's tool that hands a sub-agent's report back and ends its turn.
_SUBAGENT_HANDBACK_TOOL = "SubagentHandback"
_SUBAGENT_INTERRUPT_PREFIX = "[Request interrupted by user"

# Meta-file glob inside ``~/.claude/projects/<encoded>/<session>/subagents/``.
# One per Claude Task-tool subagent; appears alongside the matching
# ``agent-<id>.jsonl`` transcript.
_SUBAGENT_META_GLOB = "agent-*.meta.json"
# Ids a sandboxed session may supply for path names: no separators or dot segments.
_SANDBOXED_PLAIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
# Claude's built-in sub-agent spawn tool; its tool-use id is the ``toolUseId``
# stamped into each ``agent-<id>.meta.json``. Reuse the router's canonical set so
# both the current ``Agent`` name and the still-supported ``Task`` alias match.
_SUBAGENT_SPAWN_TOOL_NAMES = frozenset(AGENT_TOOL_NAMES)


def _subagent_id_from_meta_path(meta_path: Path) -> str:
    """``agent-<id>.meta.json`` / ``agent-<id>.jsonl`` → ``<id>``."""
    return meta_path.stem.removeprefix("agent-").removesuffix(".meta")


_DEFAULT_POLL_INTERVAL_S = 0.25
# An observer hook can legitimately report late — Claude Code's own startup and
# first tool call sit in front of it — so a slow start is not a failure. Notice
# it early at WARNING and only call it broken once the hook has stayed silent
# well past any plausible startup.
_TRANSCRIPT_DISCOVERY_WARNING_S = 30.0
_TRANSCRIPT_DISCOVERY_ERROR_S = 180.0
_OBSERVER_HOOK_STDERR_READ_BYTES = 64 * 1024
# Minimum spacing between pane reads. One ``tmux capture-pane`` per window feeds
# every pane-derived signal; they change on a human action or a retry backoff,
# so 2s of lag is imperceptible and keeps the subprocess rate low.
_PANE_POLL_INTERVAL_S = 2.0
# Pages of 1000 session items read to place a /rewind that landed in rebuilt history.
_REWIND_ITEM_PAGES = 20
# Polls spent asking who owns the terminal after a lost transfer response.
_REWIND_RETRY_POLLS = 60
# Claude Code names a retried request's status only from attempt 3 (or its last),
# after its own credential refreshes, so a 401/403 there outlived a refresh.
_REJECTED_API_RETRY_STATUSES = frozenset({401, 403})
# Statuses with which a server rejects an ``external_permission_mode_change``
# whose mode it does not know (a server older than this bridge). Unlike a
# transport failure, the rejection does not clear on its own.
_UNSUPPORTED_PERMISSION_MODE_STATUSES = frozenset({400, 422})
# Pause before offering a rejected mode again, so a server upgraded under a
# live runner picks the observation up without a footer change.
_REJECTED_PERMISSION_MODE_RETRY_S = 300.0
# Consecutive unreadable footers before the mode is reported as unknown.
_UNREADABLE_PERMISSION_MODE_POLLS = 3
# Bound on the per-session ring of already-relayed /btw exchange keys. The
# overlay persists (and stacks history) across polls, so a handful of keys
# covers a session's side chats while keeping the dedupe set small.
_MAX_SEEN_BTW_KEYS = 64
# Hard ceiling on one live-output poll. Child-history batches run in their own
# task, so elapsed time here means the latency-sensitive lane stopped making
# progress rather than that a healthy backlog drain simply took a long time.
_FORWARD_LOOP_STALL_DEADLINE_S = 300.0
_POST_TIMEOUT_S = 10.0
# A child-history POST carries up to 100 items and can outlast the live lane's
# budget; that lane runs off the latency-sensitive path, so it gets more room.
_SUBAGENT_POST_TIMEOUT_S = 30.0
# A failed external_session_id mirror PATCH backs off (doubling, capped): the
# mirror runs inline before transcript forwarding, so retrying every poll would
# stall live output behind each timed-out PATCH.
_EXTERNAL_SESSION_ID_RETRY_BASE_S = 5.0
_EXTERNAL_SESSION_ID_RETRY_MAX_S = 120.0
_MAX_SEEN_SOURCE_IDS = 2000
# A backlog that built up behind a failed post drains no faster than one item per interval.
_DRAIN_ITEM_INTERVAL_S = 0.25
_SUBAGENT_FORWARD_CONCURRENCY = 8
# A batch gets a bounded number of attempts before it is split into
# source-keyed individual posts. Individual transient failures stay pending
# at the durable cursor so a temporary outage cannot lose child history.
_SUBAGENT_BATCH_MAX_TRANSIENT_ATTEMPTS = 12
_CURSOR_FINGERPRINT_BYTES = 256
_FORK_COMMAND_NAMES = frozenset({"/branch", "/fork"})
_HTTP_POST_MAX_PERMANENT_FAILURES = 3
_HTTP_POST_RETRY_BASE_DELAY_S = 1.0
_HTTP_POST_RETRY_MAX_DELAY_S = 30.0
# How long one event may keep failing transiently before it's given up to the dead-letter
# file. Only healthy forwarding time counts: between confirmed posts with no failure or rate
# limit in between. So one stuck event stops looping, and no part of an outage counts.
_HTTP_POST_RETRY_BUDGET_S = 1800.0
_HTTP_POST_RETRY_BUDGET_ENV = "OMNIGENT_NATIVE_POST_RETRY_BUDGET_S"
# Clamp the backoff exponent: during an outage ``attempts`` is unbounded, and ``2 ** attempts``
# overflows float past ~1025 attempts before the delay cap applies. The cap is reached at
# attempt 6 with the defaults, so 32 leaves the schedule unchanged.
_HTTP_POST_RETRY_MAX_BACKOFF_EXPONENT = 32
_HTTP_TRANSIENT_STATUS_CODES = {408, 409, 425, 429}
_FORWARDER_REJECTION_REASONS = frozenset(
    {
        ErrorCode.FORBIDDEN,
        ErrorCode.INVALID_INPUT,
        ErrorCode.NOT_FOUND,
        "event batch exceeds count or size limit",
        "event type is not allowed on runner tunnel",
        "source_id required for tunnel replay",
        "invalid session event",
    }
)
# A 503 ``subagent_delivery_not_confirmed`` means the runner could not deliver a
# terminal sub-agent result to the parent inbox. It is retried (the work entry can
# be created slightly after the child reports terminal — a short dispatch race), but
# UNLIKE a generic 5xx it must NOT retry forever: when the parent host is gone the
# condition is permanent. Bounded so a single orphaned sub-agent cannot flood the
# shared server. The budget spans the backoff schedule (capped at 30 s) ⇒ a few
# minutes, comfortably covering the dispatch race.
_SUBAGENT_DELIVERY_NOT_CONFIRMED_MAX_ATTEMPTS = 12
_SUBAGENT_DROPPED_ITEM_REASON = "sub-agent transcript incomplete: an item could not be delivered"
_SUPERVISOR_INITIAL_BACKOFF_S = 1.0
_SUPERVISOR_MAX_BACKOFF_S = 30.0
_SUPERVISOR_HEALTHY_UPTIME_S = 60.0
# A poll that keeps failing (e.g. host credentials unavailable) backs off up to
# this delay and logs its traceback once per streak, then at most this often.
_LOOP_FAILURE_MAX_BACKOFF_S = 30.0
_LOOP_FAILURE_LOG_INTERVAL_S = 300.0

# Claude Code hook event names → Omnigent session-status values
# published on the per-conversation SSE stream. Unmapped events emit
# no status.
#
# Claude's own ``sessions/<pid>.json`` owns the running/idle badge (see
# :mod:`omnigent.harnesses.claude_native.status_file`), so these two hooks exist for
# what the file cannot express:
#
# - ``Stop`` → idle: the sub-agent terminal-delivery edge (→ parent inbox +
#   wake, via the codex-shared ``external_session_status`` path). It fires
#   exactly once per finished turn, where the PTY-activity ``idle`` was a
#   ~1s-quiescence heuristic that oscillated on mid-turn lulls, firing a
#   premature completion that idempotently locked out the real one. It also
#   carries the background-shell count. It agrees with the file rather than
#   competing with it, so arrival order does not matter — the shared edge
#   dedup collapses the pair.
# - ``StopFailure`` → failed: the file has no failure literal (it returns to
#   ``idle`` on a turn error exactly as on success), so this is the only
#   source of the red pill, ``last_task_error``, and a failed scheduled run.
#   ``_publish_status`` keeps it sticky against a trailing ``idle``; the
#   file's next ``busy`` clears it on the following turn.
_HOOK_EVENT_TO_STATUS: dict[str, str] = {
    "Stop": "idle",
    "StopFailure": "failed",
}

_logger = logging.getLogger(__name__)


@dataclass
class _TranscriptDiscoveryDiagnostics:
    """One-shot logging state while waiting for Claude's transcript path."""

    started_at: float
    warning_logged: bool = False
    error_logged: bool = False
    discovery_logged: bool = False


def _diagnostic_file_size(path: Path) -> int | None:
    """Return a diagnostic file's size, or ``None`` when it is unavailable."""
    try:
        return path.stat().st_size
    except OSError:
        return None


def _last_observer_hook_name(bridge_dir: Path) -> str | None:
    """Return the last recorded observer hook name for diagnostics."""
    try:
        state = json.loads((bridge_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    value = state.get("last_hook_event_name") if isinstance(state, dict) else None
    return value if isinstance(value, str) and value else None


def _observe_transcript_discovery(
    *,
    bridge_dir: Path,
    session_id: str,
    transcript_path: Path | None,
    diagnostics: _TranscriptDiscoveryDiagnostics,
    now: float | None = None,
) -> None:
    """Log transcript discovery, warning once it is slow and erroring once it is stuck."""
    elapsed_s = (time.monotonic() if now is None else now) - diagnostics.started_at
    if transcript_path is not None:
        if not diagnostics.discovery_logged:
            _logger.info(
                "Claude transcript path discovered; forwarding can start after %.1fs; session=%s",
                max(0.0, elapsed_s),
                session_id,
                extra={"session_id": session_id},
            )
            diagnostics.discovery_logged = True
        return
    escalate = elapsed_s >= _TRANSCRIPT_DISCOVERY_ERROR_S
    if escalate:
        if diagnostics.error_logged:
            return
    elif diagnostics.warning_logged or elapsed_s < _TRANSCRIPT_DISCOVERY_WARNING_S:
        return

    hooks_size = _diagnostic_file_size(bridge_dir / _HOOKS_FILE)
    stderr_size = _diagnostic_file_size(bridge_dir / OBSERVER_HOOK_STDERR_FILE)
    settings_present = (bridge_dir / _INVOCATION_SETTINGS_FILE).is_file()
    args = (
        max(0.0, elapsed_s),
        session_id,
        _last_observer_hook_name(bridge_dir) or "none",
        hooks_size if hooks_size is not None else "missing",
        stderr_size if stderr_size is not None else "missing",
        "present" if settings_present else "missing",
    )
    detail = (
        "transcript path after %.0fs; session=%s last_hook=%s hooks_bytes=%s "
        "observer_stderr_bytes=%s hook_settings=%s"
    )
    if escalate:
        # An idle pane nobody has used yet never fires a hook; only evidence of a
        # broken observer (stderr, hooks without a path, no settings) is an error.
        hook_failure = bool(stderr_size) or hooks_size is not None or not settings_present
        log = _logger.error if hook_failure else _logger.warning
        log(
            "Claude transcript forwarding has not started: no observer hook reported a " + detail,
            *args,
            extra={
                "session_id": session_id,
                "discovery_verdict": "hook_failure" if hook_failure else "idle",
            },
        )
        diagnostics.error_logged = True
        diagnostics.warning_logged = True
        return
    _logger.warning(
        "Claude transcript forwarding is still waiting: no observer hook has reported a " + detail,
        *args,
        extra={"session_id": session_id},
    )
    diagnostics.warning_logged = True


# Shapes of a hook-reported transcript path. ``unusable`` covers everything that is
# neither a readable regular file nor a plain absence; such a poll never reads it.
_TRANSCRIPT_FILE = "file"
_TRANSCRIPT_NOT_YET_PRESENT = "not_yet_present"
_TRANSCRIPT_UNUSABLE = "unusable"


def _transcript_shape(transcript_path: Path, transcript_root: Path | None = None) -> str:
    """
    Classify a hook-reported transcript path as readable, not yet written, or unusable.

    :param transcript_path: Transcript path reported by a hook, e.g.
        ``"/home/u/.claude/projects/-work/abc.jsonl"``.
    :returns: ``"file"`` for a readable regular file; ``"not_yet_present"`` when the
        file is absent under a searchable directory; ``"unusable"`` for anything
        else, including unreadable files, directories, a non-directory parent,
        an unsearchable ancestor, and special files.
    :param transcript_root: A sandboxed session's transcript root. When set, the
        path is classified by a confined open instead.
    """
    if transcript_root is not None:
        try:
            with open_transcript(transcript_path, transcript_root):
                return _TRANSCRIPT_FILE
        except FileNotFoundError:
            return _TRANSCRIPT_NOT_YET_PRESENT
        except OSError:
            return _TRANSCRIPT_UNUSABLE
    try:
        status = os.stat(transcript_path)
    except FileNotFoundError:
        # Missing directories are not an obstacle: the first existing ancestor decides.
        ancestor = transcript_path.parent
        while True:
            try:
                ancestor_status = os.stat(ancestor)
                break
            except FileNotFoundError:
                if ancestor.parent == ancestor:
                    return _TRANSCRIPT_UNUSABLE
                ancestor = ancestor.parent
            except OSError:
                return _TRANSCRIPT_UNUSABLE
        if S_ISDIR(ancestor_status.st_mode) and os.access(ancestor, os.X_OK):
            return _TRANSCRIPT_NOT_YET_PRESENT
        return _TRANSCRIPT_UNUSABLE
    except OSError:
        return _TRANSCRIPT_UNUSABLE
    if not S_ISREG(status.st_mode) or not os.access(transcript_path, os.R_OK):
        return _TRANSCRIPT_UNUSABLE
    return _TRANSCRIPT_FILE


def _log_new_observer_hook_stderr(
    *,
    bridge_dir: Path,
    session_id: str,
    byte_offset: int,
) -> int:
    """Relay newly captured observer-hook stderr into session-scoped runner logs."""
    path = bridge_dir / OBSERVER_HOOK_STDERR_FILE
    try:
        size = path.stat().st_size
        if size < byte_offset:
            byte_offset = 0
        if size == byte_offset:
            return byte_offset
        with path.open("rb") as handle:
            handle.seek(byte_offset)
            raw = handle.read(_OBSERVER_HOOK_STDERR_READ_BYTES)
            new_offset = handle.tell()
    except OSError:
        return byte_offset

    output = raw.decode("utf-8", errors="replace").strip()
    if output:
        _logger.error(
            "Claude observer hook wrote to stderr; session=%s stderr=%s",
            session_id,
            output,
            extra={"session_id": session_id},
        )
    return new_offset


# A longer gap between confirmed posts isn't counted as healthy forwarding: an outage no
# post noticed could hide in it.
_HEALTHY_GAP_MAX_S = 10.0


@dataclass
class _ForwardHealth:
    """
    Process-level health of Omnigent transcript/usage forwarding (#1120).

    Network trouble (connect timeouts, 503s, resets) makes the forwarder's
    event posts fail. Transient failures are retried until they get through
    and permanent ones are eventually dropped, but either way a sustained
    outage previously surfaced only as scattered per-item warnings. This
    tracks consecutive post failures so a real outage escalates to a
    single loud signal instead of staying effectively silent.

    Unlike the codex forwarder (which counts only its bounded-retry give-ups),
    the claude forwarder retries transient failures forever, so every failed
    post is counted here — that is what makes the indicator fire for the
    503/connect-timeout outages #1120 is about, not just permanent 4xx drops.

    :param consecutive_failures: Post failures since the last success.
    :param degraded_logged: Whether the degraded-sync edge has already
        been logged for the current outage (so it logs once, not per item).
    :param healthy_s: Seconds of healthy forwarding: time between confirmed posts with no
        failed or rate-limited post between them.
    :param healthy_since: Monotonic time of the last confirmed post with no failure since,
        or ``None``.
    """

    consecutive_failures: int = 0
    degraded_logged: bool = False
    healthy_s: float = 0.0
    healthy_since: float | None = None


# After this many consecutive post failures, sync is treated as degraded and
# escalated once to ERROR. Small enough to fire during a real outage, large
# enough to ride out a transient blip the retries already cover.
_FORWARD_DEGRADED_THRESHOLD = 5
_forward_health = _ForwardHealth()


def _reset_forward_health() -> None:
    """
    Reset forward-health tracking (test seam / new forwarder lifetime).

    :returns: None.
    """
    global _forward_health
    _forward_health = _ForwardHealth()


def _note_forward_success() -> None:
    """
    Record a successful (or ambiguously-delivered) forward, clearing any
    degraded-sync state.

    :returns: None.
    """
    if _forward_health.degraded_logged:
        _logger.info(
            "claude-native forward sync recovered after %d consecutive failures",
            _forward_health.consecutive_failures,
        )
    _forward_health.consecutive_failures = 0
    _forward_health.degraded_logged = False


def _note_confirmed_delivery() -> None:
    """Record that the server confirmed a post: forwarding was healthy since the previous one
    unless a post failed or was rate limited in between, or the gap was too long to tell."""
    now = time.monotonic()
    since = _forward_health.healthy_since
    if since is not None and now - since <= _HEALTHY_GAP_MAX_S:
        _forward_health.healthy_s += now - since
    _forward_health.healthy_since = now


def _note_forwarding_interrupted() -> None:
    """Record that a post failed or was rate limited, which ends a healthy stretch."""
    _forward_health.healthy_since = None


def _post_retry_budget_s() -> float:
    """Return the per-event retry budget, from ``OMNIGENT_NATIVE_POST_RETRY_BUDGET_S`` if set."""
    raw = os.environ.get(_HTTP_POST_RETRY_BUDGET_ENV)
    try:
        budget = float(raw) if raw else _HTTP_POST_RETRY_BUDGET_S
    except ValueError:
        return _HTTP_POST_RETRY_BUDGET_S
    return budget if budget > 0 else _HTTP_POST_RETRY_BUDGET_S


def _exhausted_cause(decision: _PostRetryDecision) -> str:
    """Name why a post was given up, for its drop log line."""
    if decision.permanent:
        return "permanent HTTP failures"
    if decision.budget_exhausted:
        return "transient HTTP failures that outlasted the retry budget"
    return "repeated failures past the retry limit"


def _note_forward_failure(retry_key: str, exc: httpx.HTTPError, *, session_id: str) -> None:
    """
    Record a forward post failure; escalate once when sync degrades.

    :param retry_key: Stable retry key of the failed post, e.g.
        ``"item:source-1"``.
    :param exc: The latest failed post's HTTP exception.
    :param session_id: Session targeted by the failed post.
    :returns: None.
    """
    _forward_health.consecutive_failures += 1
    if (
        _forward_health.consecutive_failures >= _FORWARD_DEGRADED_THRESHOLD
        and not _forward_health.degraded_logged
    ):
        _logger.error(
            "claude-native forward sync degraded: %d consecutive Omnigent "
            "event-post failures; transcript/usage mirroring may be incomplete "
            "(latest key=%s)",
            _forward_health.consecutive_failures,
            retry_key,
            extra={
                "session_id": session_id,
                "event_name": "claude_forward_sync_degraded",
                "attributes": {
                    "exception_type": type(exc).__name__,
                    "http_status": _http_status_for_log(exc),
                },
            },
        )
        _forward_health.degraded_logged = True


@dataclass
class _CompactionSkipStats:
    """
    Process-level counters for skipped compaction-summary records.

    An ``isCompactSummary`` transcript record is skipped (not persisted as a
    boundary) whenever :func:`_consume_pending_compaction` finds no
    consumable pending token. Two causes must be told apart so a genuinely
    missed ``PreCompact`` is observable instead of silently dropped:

    * ``expected_skip`` — a historical/replayed summary or the trailing
      duplicate of a boundary the hook path already persisted. Benign; the
      durable state shows a prior boundary or an in-flight cycle.
    * ``precompact_miss`` — no token AND no boundary ever persisted for this
      session's compaction state. This is the flaky-hook failure mode the
      fix targets on the transcript side too; it means the boundary was NOT
      captured, so it is escalated to a warning and counted to measure the
      true miss rate.

    :param expected_skip: Count of benign skips since process start / reset.
    :param precompact_miss: Count of skips with no pending token and no
        persisted boundary — a true, observable ``PreCompact`` miss.
    """

    expected_skip: int = 0
    precompact_miss: int = 0


_compaction_skip_stats = _CompactionSkipStats()


def _reset_compaction_skip_stats() -> None:
    """
    Reset the compaction-skip counters (test seam / new forwarder lifetime).

    :returns: None.
    """
    global _compaction_skip_stats
    _compaction_skip_stats = _CompactionSkipStats()


@dataclass(frozen=True)
class HookForwardState:
    """
    Durable cursor for the hooks-to-status forwarder.

    :param event_cursor: One-based hook record index already
        forwarded. ``0`` means no hook events have been forwarded yet.
    :param byte_offset: Byte offset already forwarded. ``None`` means
        the state was written by an older line-cursor-only forwarder
        and must be migrated with one compatibility scan.
    :param cursor_fingerprint: Hash of bytes immediately before
        ``byte_offset``. Used to detect truncation/replacement before
        seeking into a stale offset.
    :param posted_compaction_status_key: Identity of a successfully posted
        compaction status whose hook cursor is still held for snapshot retries.
    """

    event_cursor: int
    byte_offset: int | None = None
    cursor_fingerprint: str | None = None
    posted_compaction_status_key: str | None = None


@dataclass(frozen=True)
class _PendingCompaction:
    """
    One in-flight compaction awaiting its boundary persist.

    Minted from a ``PreCompact`` hook and consumed by whichever
    completion signal arrives first — the transcript's
    ``isCompactSummary`` record (primary, durable) or the
    ``SessionStart source=compact`` hook (secondary, best-effort).

    :param seq: Monotonic sequence number for this compaction within the
        session, e.g. ``3``. Used as the idempotency key so a boundary is
        persisted exactly once even if both completion signals arrive.
    :param claude_session_id: Claude-native session uuid captured from the
        ``PreCompact`` hook, or ``None`` when the hook omitted it. Used to
        correlate the completion signal to this compaction; ``None`` acts
        as a wildcard match.
    :param transcript_path: Claude transcript path from the ``PreCompact``
        hook as a string, or ``None`` when absent. Also used for
        correlation with wildcard semantics.
    :param seen_at: Unix timestamp the ``PreCompact`` fired (its hook
        record's ``recorded_at``), e.g. ``1779922393.2``, or ``None`` when the
        record carried none or the token was minted by a standalone completion
        hook. The hook-driven snapshot only binds to a ``compact_boundary``
        written after it; an undated token has no lower bound.
    """

    seq: int
    claude_session_id: str | None = None
    transcript_path: str | None = None
    seen_at: float | None = None


@dataclass(frozen=True)
class CompactionForwardState:
    """
    Durable compaction-boundary reconciliation state.

    Persisted at ``{bridge_dir}/compaction_forwarder.json`` and shared by the
    hook and transcript forwarders. A compaction is bracketed by a
    ``PreCompact`` hook and completed by *either* the transcript's
    ``isCompactSummary`` record *or* the ``SessionStart source=compact`` hook;
    both reconcile against one durable token so exactly one Omnigent
    ``compaction`` boundary is persisted per compaction, regardless of arrival
    order or a missing completion hook.

    :param pending: The compaction awaiting a boundary persist, or ``None``.
    :param last_seq: Highest sequence number minted so far; each ``PreCompact``
        increments it so keys are never reused.
    :param persisted_seqs: Sequence numbers whose boundary POST succeeded,
        bounded to :data:`_MAX_PERSISTED_COMPACTION_SEQS`; blocks re-persist on
        a cursor rewind or restart.
    :param last_precompact_cursor: Highest hook ``event_cursor`` already minted;
        de-dupes the ``PreCompact`` edge across the twice-per-poll scan.
    :param expect_completion_ack: One-shot flag: a transcript boundary just
        persisted and a paired completion hook may still trail it, so the
        standalone-completion path absorbs (not re-persists) that hook.
    :param expect_completion_ack_seq: The ``seq`` that armed
        :attr:`expect_completion_ack`; the trailing hook is absorbed only when
        this seq is in :attr:`persisted_seqs`, otherwise the path biases to
        persisting a fresh boundary. Zero means no ack armed (or a legacy state
        file).
    """

    pending: _PendingCompaction | None = None
    last_seq: int = 0
    persisted_seqs: tuple[int, ...] = ()
    last_precompact_cursor: int = 0
    expect_completion_ack: bool = False
    expect_completion_ack_seq: int = 0


@dataclass(frozen=True)
class SubagentEntry:
    """
    Per-sub-agent forwarder cursor.

    One of these per Claude-side sub-agent. Tracks the Omnigent child
    Conversation id we minted (so subsequent items POST to the
    right session), the transcript file byte offset already
    forwarded, and the wall-clock timestamp of the last item we
    saw (for the idle-status heuristic).

    :param subagent_id: Stable Claude-side identifier, also the
        ``agent-<id>`` filename stem, e.g. ``"a5c7effac5a9a35ab"``.
    :param child_conversation_id: Omnigent child Conversation id minted
        by the server's ``external_subagent_start`` handler,
        e.g. ``"conv_child456"``.
    :param parent_subagent_id: Claude-side id of the immediate parent
        sub-agent, or ``None`` when the top-level session spawned this
        agent.
    :param byte_offset: Bytes already forwarded from the sub-agent's
        ``.jsonl``. ``0`` means we haven't read anything yet (the
        common case when the sub-agent has just been created).
    :param seen_source_ids: Recently-posted transcript item source
        ids for this child. Preserved separately from ``byte_offset``
        so a failed later item can leave the cursor behind without
        re-posting earlier accepted items on the next poll.
    :param last_activity_ts: Unix timestamp of the most recent item
        observed in this sub-agent's transcript. Used by the inactivity
        heuristic — when ``now - last_activity_ts >
        _SUBAGENT_IDLE_THRESHOLD_S`` we publish an
        ``subagent.status`` event with ``idle: true``. The server publishes
        idle but never forwards this observation as a terminal edge.
        ``None`` means no items have been seen, so the heuristic cannot fire.
    :param last_status: Last observation handled for this sub-agent:
        ``running``, ``idle``, or ``failed``. An ``idle`` observation is sent
        through ``subagent.status`` or skipped for an older server. ``None``
        means no observation has been handled yet.
    :param delivery_error: Durable reason the mirrored transcript is
        incomplete. After inactivity it reports ``failed`` instead of idle.
    :param mid_turn: Whether the forwarded items leave the child's turn open
        (see :func:`_leaves_turn_open`), so inactivity waits for
        ``_SUBAGENT_MID_TURN_IDLE_THRESHOLD_S``.
    :param observed_model: Latest verbatim ``message.model`` in the child's
        own transcript, e.g. ``"claude-haiku-4-5"``. Sticky, because a later
        read window may carry no assistant record. ``None`` until one is seen.
    :param posted_model: Last model reported to the child session via
        ``external_model_change``. Left behind ``observed_model`` after a
        failed post so the next poll retries.
    :param parked_by_run: For a start given up after its retry budget (empty child id), the
        forwarder run that parked it; a later run tries it again. ``None`` for a rejected
        start, which stays parked.
    """

    subagent_id: str
    child_conversation_id: str
    parent_subagent_id: str | None = None
    byte_offset: int = 0
    seen_source_ids: tuple[str, ...] = ()
    last_activity_ts: float | None = None
    last_status: str | None = None
    delivery_error: str | None = None
    mid_turn: bool = False
    observed_model: str | None = None
    posted_model: str | None = None
    parked_by_run: str | None = None


@dataclass(frozen=True)
class SubagentForwardState:
    """
    Durable cursor map for the claude-native sub-agent forwarder.

    Persisted at ``{bridge_dir}/subagent_forwarder.json`` so a
    forwarder restart picks up where we left off — re-reading the
    on-disk ``subagents/`` directory and posting only items past
    each tracked sub-agent's ``byte_offset``.

    :param subagents: Map from Claude-side ``subagent_id`` to the
        per-sub-agent entry. New sub-agents discovered on disk are
        inserted here after the Omnigent server returns a child
        Conversation id.
    """

    subagents: dict[str, SubagentEntry]


@dataclass(frozen=True)
class _PendingSubagentItem:
    """One unsent child item and the record cursor it may complete."""

    item: ClaudeTranscriptItem
    checkpoint_after: int | None = None
    drop_reason: str | None = None


@dataclass
class _SessionEventBatchCapability:
    """Cache whether this server accepts arrays at the session-events route."""

    supported: bool | None = None


@dataclass
class _SubagentStatusCapability:
    """Remember an unsupported idle event for this forwarder's server connection."""

    supported: bool = True

    async def post_idle(self, client: httpx.AsyncClient, *, session_id: str) -> bool:
        """Post an idle observation, or skip it once an old server rejects the type.

        :param client: Omnigent HTTP client.
        :param session_id: Child session receiving the observation.
        :returns: Whether the server accepted the observation.
        :raises httpx.HTTPError: For failures other than an unknown event type.
        """
        if not self.supported:
            return False
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "subagent.status", "data": {"idle": True}},
        )
        if resp.status_code == 400:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            error = payload.get("error") if isinstance(payload, dict) else None
            if (
                isinstance(error, dict)
                and error.get("code") == "invalid_input"
                and isinstance(error.get("message"), str)
                and error["message"].startswith("Unknown event type: 'subagent.status'.")
            ):
                if self.supported:
                    _logger.info(
                        "Omnigent server does not accept subagent.status; "
                        "skipping idle observations until the forwarder restarts"
                    )
                self.supported = False
                return False
        resp.raise_for_status()
        return True


class _SubagentStateCheckpoint:
    """Serialize concurrent child cursor updates into one durable state file."""

    def __init__(self, bridge_dir: Path, state: SubagentForwardState) -> None:
        self._bridge_dir = bridge_dir
        self._state = state
        self._lock = asyncio.Lock()

    @property
    def state(self) -> SubagentForwardState:
        """Return the latest merged state."""
        return self._state

    async def put(self, entry: SubagentEntry) -> None:
        """Merge and durably write one child cursor without losing peers."""
        async with self._lock:
            self._state = SubagentForwardState(
                subagents={**self._state.subagents, entry.subagent_id: entry}
            )
            await _write_subagent_forward_state_async(self._bridge_dir, self._state)


@dataclass(frozen=True)
class TranscriptForwardState:
    """
    Durable cursor for a Claude transcript forwarder.

    :param transcript_path: Transcript JSONL file whose cursor was
        recorded.
    :param line_cursor: One-based line cursor already forwarded into
        AP. ``0`` means no lines from the current transcript have
        been forwarded yet.
    :param byte_offset: Transcript byte offset already forwarded.
        ``None`` means the state was written by an older
        line-cursor-only forwarder and must be migrated with one
        compatibility scan.
    :param current_response_id: Response id for a Claude assistant
        turn that spans multiple forwarder polls.
    :param seen_source_ids: Recently-posted transcript item source
        ids. This makes retries and restarts idempotent even if the
        line cursor was not advanced before a cancellation.
    :param cursor_fingerprint: Hash of bytes immediately before
        ``byte_offset``. Used to detect truncation/replacement before
        seeking into a stale offset.
    :param settled_response_id: Response id of a turn whose terminal
        ``Stop`` edge was posted. Assistant output still inheriting it
        is a scheduled/automatic wake (cron / wakeup firings write no
        user transcript entry) and opens a new marked turn. Persisted
        so a forwarder restart inside the wake gap keeps the boundary.
    :param pending_settled_response_id: Settle recorded by the ``Stop``
        edge but not yet promoted to ``settled_response_id`` (promotion
        waits for transcript quiescence). Persisted so a restart inside
        that window doesn't lose the settle — the hook cursor has
        already advanced past the Stop edge and won't re-read it.
    :param pending_settled_at: Hook timestamp distinguishing later peer input
        from delayed observations of the stopped turn's input.
    :param settled_at: Stop-edge timestamp of ``settled_response_id``.
    :param stop_hook_feedback_at: Time of the latest Stop hook feedback prompt;
        Stop edges recorded before it were blocked and must not settle a turn.
    :param api_error_context: Latest explicit API error, kept while the next turn
        has no output yet. Cleared by subsequent output and persisted for retries.
    :param api_error_response_id: Response that produced the retained API error.
        A queued prompt can clear ``current_response_id`` before its hook posts.
    :param rewound_parent_uuid: Record the conversation was last rewound to, so
        the one prompt that continues from there is not a second rewind.
    :param rewound_resume_offset: Where this session's cursor started after that
        rewind; only the first prompt from there on is exempt.
    """

    transcript_path: Path
    line_cursor: int
    byte_offset: int | None = None
    current_response_id: str | None = None
    seen_source_ids: tuple[str, ...] = ()
    cursor_fingerprint: str | None = None
    settled_response_id: str | None = None
    pending_settled_response_id: str | None = None
    pending_settled_at: float | None = None
    settled_at: float | None = None
    stop_hook_feedback_at: float | None = None
    api_error_context: FailureContext | None = None
    api_error_response_id: str | None = None
    rewound_parent_uuid: str | None = None
    rewound_resume_offset: int | None = None


@dataclass(frozen=True)
class DeltaForwardState:
    """
    Durable cursor for the assistant-text delta forwarder.

    Tracks the byte offset already consumed from
    ``<bridge_dir>/message_deltas.jsonl``. Unlike the transcript cursor
    this is NOT tied to a transcript path and is NOT reset on
    ``/clear`` / ``/fork``: the deltas file belongs to the long-lived
    Claude process and keeps growing across Omnigent session rotations, so the
    offset stays monotonic and each new chunk is forwarded to whatever
    Omnigent session is active when it is read.

    :param byte_offset: Byte offset after the last forwarded chunk.
        ``0`` means nothing has been forwarded yet.
    """

    byte_offset: int = 0


@dataclass
class _ForwardDedupeState:
    """
    Last values the forwarder POSTed, kept to suppress duplicate
    ``external_*`` events when Claude rewrites the same block each poll.

    Mutated in place by :func:`_forward_available_items` so the run loop
    carries the dedupe baseline across polls without threading a
    positional tuple back out. Reset on ``/clear`` and ``/fork``
    rotations alongside the other per-session state.

    :param usage: Last ``message.usage`` snapshot POSTed via
        ``external_session_usage``, or ``None`` if none yet.
    :param context_window: Last context-window POSTed, or ``None``.
    :param observed_model: Last VERBATIM model seen (statusLine or
        transcript), sticky across polls (the incremental window often
        carries no fresh ``message.model``), e.g.
        ``"claude-opus-4-8[1m]"``. ``None`` until first seen.
    :param posted_model: Last verbatim model POSTed via
        ``external_model_change``. Every observation posts — the first
        one is the launch report that seeds the session's
        ``reported_model``. Left behind ``observed_model`` on a failed
        POST so the next poll retries. ``None`` until the first post.
    :param posted_cost: Last DISPLAY cost (USD) POSTed as
        ``cumulative_cost_usd`` — the statusLine total ``S`` verbatim.
        ``None`` until the first cost post. Used to dedupe so a steady
        cost isn't re-POSTed every poll.
    :param posted_policy_cost: Last POLICY/budget cost (USD) POSTed as
        ``policy_cost_usd`` — ``max(S, transcript estimate)``, the
        real-time figure the cost-budget gate reads. Tracked separately
        from ``posted_cost`` because it advances mid-turn (with in-flight
        sub-agent spend) while ``S`` stays frozen. ``None`` until first
        post.
    :param observed_title: Last ``custom-title`` seen in the transcript,
        sticky across polls, e.g. ``"auth-refactor"``. ``None`` until the
        operator runs ``/rename``.
    :param posted_title: Last title POSTed via
        ``external_session_title``. Unlike ``posted_model`` this is NOT
        seeded without a POST — a ``custom-title`` record only exists
        because the operator renamed the session, so the first
        observation is a real change worth mirroring. Left behind
        ``observed_title`` on a failed POST so the next poll retries.
    :param recorded_token_usage: Last token counters recorded on a
        ``claude_native.usage`` span as ``gen_ai.usage.*``. Deduped
        separately from ``usage`` because that snapshot also moves on
        context/cache churn: re-recording an unchanged figure would
        multiply-count it in any backend that sums usage across spans.
        ``None`` until the first recording.
    """

    usage: dict[str, float] | None = None
    context_window: int | None = None
    recorded_token_usage: dict[str, int] | None = None
    observed_model: str | None = None
    posted_model: str | None = None
    input_boundaries: ClaudeInputBoundaries = field(
        default_factory=ClaudeInputBoundaries, compare=False, repr=False
    )
    observed_title: str | None = None
    posted_title: str | None = None
    # Last DISPLAY cost (USD) POSTed as ``cumulative_cost_usd`` — the
    # statusLine total ``S`` verbatim (matches /cost in the Claude TUI).
    # Kept to suppress duplicate posts when S hasn't advanced.
    posted_cost: float | None = None
    # Last POLICY/budget cost (USD) POSTed as ``policy_cost_usd`` —
    # ``max(S, forwarder transcript estimate)``, which reflects in-flight
    # sub-agent spend so the gate can block mid-turn. Separate baseline
    # because it can advance while ``posted_cost`` (S) is frozen.
    posted_policy_cost: float | None = None
    # Last per-child transcript cost estimates POSTed as ``subagent_costs_usd``.
    posted_subagent_costs: dict[str, float] | None = None
    # Last permission mode POSTed as ``external_permission_mode_change`` —
    # mirrors the launch mode and any in-pane shift+tab switch, neither of
    # which the web UI can observe on its own.
    posted_permission_mode: str | None = None
    # Observation advances even when delivery fails; a pending switch must
    # survive retries, including a switch back to the last posted mode.
    observed_permission_mode: str | None = None
    permission_mode_change_pending: bool = False
    unreadable_permission_mode_polls: int = 0
    # Mode the server rejected as unsupported, skipped until the pane shows
    # another mode or the retry deadline passes, so a mixed-version
    # deployment is not re-posted every poll.
    rejected_permission_mode: str | None = None
    rejected_permission_mode_retry_at: float = 0.0
    # Monotonic deadline before which the next pane capture is skipped, so the
    # single ``capture-pane`` subprocess (feeding both the permission-mode and
    # /btw signals) spawns at _PANE_POLL_INTERVAL_S, not every poll.
    pane_next_read: float = 0.0
    # Turn-settle latch driving the scheduled-wake boundary. The Stop edge
    # records the ended turn's id as PENDING; it activates (moves to
    # ``settled_response_id``) only once a fully-consumed transcript batch
    # carries no assistant output for it — transcript items can surface after
    # the Stop edge, and latching immediately would mis-read that tail as a
    # scheduled wake. Assistant
    # output inheriting the ACTIVE settled id gets a fresh turn id plus a
    # ``[System: scheduled prompt fired]`` marker (see the bridge parser).
    pending_settled_response_id: str | None = None
    pending_settled_at: float | None = None
    settled_response_id: str | None = None
    settled_at: float | None = None
    # Time of the latest Stop hook feedback prompt, i.e. of the latest blocked Stop.
    stop_hook_feedback_at: float | None = None
    # Failed cost posts are retried by this long-running poll loop. Without a
    # retry gate, an edge 429 turns the poll interval into a request storm and
    # prevents the limiter from recovering.
    cost_retry_not_before: float = 0.0
    cost_retry_failures: int = 0
    # The ``PreCompact`` ``seq`` to dismiss when the transcript phase sees a
    # ``/compact`` refusal (``is_compact_noop``), else ``None``. The dismissal
    # is DEFERRED until after the hook phase, because the ``PreCompact`` hook
    # (which raises the spinner via ``in_progress``) is forwarded after
    # transcript items in the same poll — dismissing first would clear nothing
    # and then the hook would strand a fresh spinner. Scoped to the specific
    # seq (not a bare flag) and cleared every poll: the prescan mints the
    # token before the transcript phase and Claude writes ``PreCompact``
    # before the refusal stdout, so the refused compaction's token is already
    # pending when the refusal is seen. Keying to that seq stops a refusal
    # whose ``PreCompact`` was missed from later hijacking an unrelated
    # genuine compaction's token.
    pending_compaction_dismiss_seq: int | None = None
    # /btw side-chat relay. The overlay is never persisted (transcript,
    # deltas and hooks are all empty for it), so it is scraped read-only from
    # the shared pane capture. ``posted_btw_keys`` rings the (question, answer)
    # hashes already relayed so the persistent, history-stacking overlay isn't
    # re-posted every poll. ``btw_pending_key`` requires the same exchange on
    # two consecutive reads before posting, so a torn capture can't relay a
    # partial answer.
    btw_pending_key: str | None = None
    posted_btw_keys: dict[str, None] = field(default_factory=dict)
    # The rewind last acted on, so one whose move failed is not found again by the
    # prompt that continues it.
    rewind_mark: RewindMark | None = None
    # Why forwarding is halted after a rewind that may have moved the terminal, or whose
    # finishing failed. Nothing is forwarded for the session while this is set, so the
    # continuation is never posted to the session it branched away from. In memory only: a
    # runner restart forwards again.
    rewind_halted: str | None = None
    # A rewind refused with a rate limit before anything moved, tried again by later polls.
    rewind_retry: _RewindRetry | None = None
    # The old session of a finished rewind that still has to be released, retried per poll.
    old_session_release: _PendingRelease | None = None
    # Hook cursor of the latest parent prompt; it identifies a turn before any output.
    prompt_submit_cursor: int | None = None
    # The visible API retry already reported as failed / interrupted, and its prompt;
    # they clear once the retry row leaves the pane or a newer prompt is submitted.
    api_retry_reported: bool = False
    api_retry_interrupted: bool = False
    api_retry_prompt_cursor: int | None = None
    api_retry_observed_hooks: HookForwardState | None = None
    # The report id of the latest prompt's API-retry failure: that turn's own Stop or
    # StopFailure posts under the same id, so the parent takes the turn once.
    api_retry_report_id: str | None = None
    # Source ids of the latest turn's output in the latest read, mirrored yet or not. Prompts
    # and local commands are no turn's output, though they are read after the turn ends.
    turn_output_sources: frozenset[str] = frozenset()
    # That output and the report id of the latest turn end whose post failed, as one refused
    # for want of a dispatch: an item of it dropped later reports under the same id, so the
    # parent takes the turn once.
    refused_turn_report: tuple[frozenset[str], str] | None = None
    # Session already logged as moved off this runner, so the notice is not
    # repeated for every item dropped afterwards.
    session_not_bound_logged_for: str | None = None
    # The cost a cold resume seeded into this Claude process, read from the
    # bridge dir once (see ``_resume_adjusted_status_cost``).
    resume_cost_baseline: ResumeCostBaseline | None = None
    resume_cost_baseline_read: bool = False


@dataclass(frozen=True)
class _TranscriptCostCacheEntry:
    """
    Cached cumulative-cost computation for one transcript file.

    The cost is recomputed only when the file's byte size changes, so the
    forwarder doesn't re-parse an unchanged transcript on every (0.25s)
    poll. Growth prices only the appended records unless the bytes before
    the tallied offset changed, as a compaction rewrite does.

    :param size: File size in bytes when ``cost_usd`` was computed,
        e.g. ``81920``.
    :param cost_usd: Cumulative USD cost computed from the transcript at
        that size, or ``None`` when nothing could be priced.
    :param tally: Per-response costs priced so far, continued when the
        transcript grows.
    """

    size: int
    cost_usd: float | None
    tally: TranscriptCostTally | None = None


@dataclass
class _PostRetryEntry:
    """
    In-memory retry state for one outbound Omnigent event.

    :param attempts: Number of failed post attempts observed.
    :param next_attempt_at: Monotonic timestamp before which the
        forwarder should not retry this event.
    :param healthy_seen: :attr:`_ForwardHealth.healthy_s` at this event's latest failure, or
        ``None`` before its first failure and after a 429.
    :param stuck_s: Seconds this event kept failing while other posts got through.
    """

    attempts: int = 0
    next_attempt_at: float = 0.0
    healthy_seen: float | None = None
    stuck_s: float = 0.0


@dataclass(frozen=True)
class _PostRetryDecision:
    """
    Result of recording one outbound Omnigent post failure.

    :param attempts: Number of failed attempts for this event after
        the current failure.
    :param delay_s: Seconds until the next retry should be attempted.
    :param exhausted: Whether the applicable retry budget was exhausted.
    :param permanent: Whether the failure is classified as a
        permanent HTTP rejection.
    :param budget_exhausted: Whether a transient failure was given up because it
        outlasted its retry budget.
    """

    attempts: int
    delay_s: float
    exhausted: bool
    permanent: bool
    budget_exhausted: bool = False


class _PostRetryTracker:
    """
    Track bounded retries and backoff for Omnigent event posts.

    Permanent 4xx-style HTTP rejections are retried a small number of
    times before the forwarder marks the item failed and advances the
    cursor. Transient HTTP/network failures keep retrying with
    backoff so Omnigent outages do not silently drop transcript data.
    One event that keeps failing for the retry budget while other posts get
    through is given up the same way, so it can't loop at the backoff cap
    forever.

    This is not a :mod:`tenacity` wrapper because retry attempts must
    be interleaved with durable cursor writes and the forwarder's poll
    loop. Sleeping inside a decorator would block unrelated hook/item
    work behind one poisoned event.
    """

    def __init__(
        self,
        *,
        max_permanent_attempts: int = _HTTP_POST_MAX_PERMANENT_FAILURES,
        max_not_confirmed_attempts: int = _SUBAGENT_DELIVERY_NOT_CONFIRMED_MAX_ATTEMPTS,
        base_delay_s: float = _HTTP_POST_RETRY_BASE_DELAY_S,
        max_delay_s: float = _HTTP_POST_RETRY_MAX_DELAY_S,
        rate_limit_gate: RateLimitGate | None = None,
        transient_budget_s: float | None = None,
    ) -> None:
        """
        Initialize an empty retry tracker.

        :param max_permanent_attempts: Attempts before a permanent
            failure is exhausted.
        :param max_not_confirmed_attempts: Attempts before a
            ``subagent_delivery_not_confirmed`` 503 is exhausted.
        :param base_delay_s: Initial retry delay in seconds.
        :param max_delay_s: Maximum retry delay in seconds.
        :param rate_limit_gate: Gate shared with the session's other trackers: a 429 on
            any of their posts holds back all of them.
        :param transient_budget_s: Seconds one event may keep failing transiently while
            other posts get through, e.g. ``1800.0``. Defaults to
            :data:`_HTTP_POST_RETRY_BUDGET_S`, or ``OMNIGENT_NATIVE_POST_RETRY_BUDGET_S``.
        :returns: None.
        """
        self._rate_limit_gate = rate_limit_gate
        self._transient_budget_s = (
            _post_retry_budget_s() if transient_budget_s is None else transient_budget_s
        )
        self._max_permanent_attempts = max(1, max_permanent_attempts)
        self._max_not_confirmed_attempts = max(1, max_not_confirmed_attempts)
        self._base_delay_s = max(0.0, base_delay_s)
        self._max_delay_s = max(0.0, max_delay_s)
        self._entries: dict[str, _PostRetryEntry] = {}
        # Set by a failed post: the backlog behind it drains gradually instead of in one burst.
        self.draining = False

    @property
    def rate_limit_gate(self) -> RateLimitGate | None:
        """The rate-limit gate this tracker shares with the session's other posts, if any."""
        return self._rate_limit_gate

    def retry_delay_s(self, key: str) -> float | None:
        """
        Return remaining delay for ``key`` if a retry is not due yet.

        :param key: Stable retry key, e.g. ``"item:source-1"``.
        :returns: Remaining seconds to wait, or ``None`` when the
            caller may attempt the post now.
        """
        remaining = 0.0 if self._rate_limit_gate is None else self._rate_limit_gate.remaining_s()
        entry = self._entries.get(key)
        if entry is not None:
            remaining = max(remaining, entry.next_attempt_at - time.monotonic())
        if remaining <= 0:
            return None
        return remaining

    def has_retry_state(self, key: str) -> bool:
        """Return whether ``key`` has a recorded failure awaiting retry."""
        return key in self._entries

    def has_pending_retry_prefix(self, prefix: str) -> bool:
        """Return whether a retry under ``prefix`` is waiting for backoff."""
        now = time.monotonic()
        return any(
            key.startswith(prefix) and entry.next_attempt_at > now
            for key, entry in self._entries.items()
        )

    def clear(self, key: str, *, delivered: bool = True) -> None:
        """
        Remove retry state for a successfully handled event.

        :param key: Stable retry key, e.g. ``"hook:2:idle"``.
        :param delivered: ``False`` after an ambiguous failure the caller won't retry; only a
            confirmed delivery resets the shared rate-limit backoff.
        :returns: None.
        """
        self.discard(key)
        if delivered and self._rate_limit_gate is not None:
            self._rate_limit_gate.reset()
        if delivered:
            _note_confirmed_delivery()
        else:
            # An unconfirmed delivery may mean trouble, so it ends a healthy stretch too.
            _note_forwarding_interrupted()
        # A cleared key means the post got through (or was ambiguously
        # delivered); reset process-level forward-sync health (#1120).
        _note_forward_success()

    def discard(self, key: str) -> None:
        """Remove retry state for an event no longer being delivered."""
        self._entries.pop(key, None)

    def clear_snapshot_failure(self, key: str) -> None:
        """Remove local snapshot retry state without changing HTTP health."""
        self.discard(key)

    def snapshot_fallback_due(self, key: str) -> bool:
        """Use the SDK fallback on the final local snapshot attempt."""
        entry = self._entries.get(key)
        return _COMPACTION_SNAPSHOT_MAX_FAILURES <= 1 or (
            entry is not None and entry.attempts >= _COMPACTION_SNAPSHOT_MAX_FAILURES - 1
        )

    def record_failure(
        self,
        key: str,
        exc: httpx.HTTPError,
        *,
        session_id: str,
        max_transient_attempts: int | None = None,
        give_up_after_budget: bool = True,
    ) -> _PostRetryDecision:
        """
        Record one failed post and compute the next retry action.

        :param key: Stable retry key, e.g. ``"item:source-1"``.
        :param exc: HTTP exception raised while posting the event.
        :param session_id: Session targeted by the failed post.
        :param max_transient_attempts: Optional batch budget before splitting
            into individual requests. An individual transient failure is given up only
            once it has failed for the retry budget while other posts got through.
        :param give_up_after_budget: ``False`` for a caller that retries until the post
            lands: it keeps its capped backoff past the budget instead of starting over.
        :returns: Retry decision for this failure.
        """
        # Count every failed post (transient or permanent) so a sustained
        # outage escalates once to a degraded-sync signal (#1120).
        _note_forward_failure(key, exc, session_id=session_id)
        _note_forwarding_interrupted()
        entry = self._entries.get(key)
        if entry is None:
            entry = _PostRetryEntry()
            self._entries[key] = entry
        entry.attempts += 1
        permanent = _is_permanent_http_error(exc)
        not_confirmed = _is_subagent_delivery_not_confirmed(exc)
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        if status == 429:
            # A rate limit isn't specific to this event: neither the stretch up to it nor
            # the wait after it counts toward the budget.
            entry.healthy_seen = None
        else:
            if entry.healthy_seen is not None and not permanent:
                # Only healthy forwarding since this event last failed counts toward its
                # budget, so no part of an outage or a rate limit's wait ever does.
                entry.stuck_s += _forward_health.healthy_s - entry.healthy_seen
            entry.healthy_seen = _forward_health.healthy_s
        stuck = (
            give_up_after_budget
            and not permanent
            and status != 429
            and entry.stuck_s >= self._transient_budget_s
        )
        give_up = stuck or (
            (permanent and entry.attempts >= self._max_permanent_attempts)
            or (not_confirmed and entry.attempts >= self._max_not_confirmed_attempts)
            or (
                not permanent
                and not not_confirmed
                and max_transient_attempts is not None
                and entry.attempts >= max(1, max_transient_attempts)
            )
        )
        response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
        # A 429 holds back the session's other posts even when it exhausts this key.
        rate_limit_wait = 0.0
        if self._rate_limit_gate is not None and response is not None:
            if response.status_code == 429:
                rate_limit_wait = self._rate_limit_gate.record_rate_limit(response)
        if give_up:
            self._entries.pop(key, None)
            return _PostRetryDecision(
                attempts=entry.attempts,
                delay_s=0.0,
                exhausted=True,
                permanent=permanent,
                budget_exhausted=stuck,
            )
        exponent = min(max(0, entry.attempts - 1), _HTTP_POST_RETRY_MAX_BACKOFF_EXPONENT)
        backoff_s = min(
            self._base_delay_s * (2**exponent),
            self._max_delay_s,
        )
        # Honor a rate limit's Retry-After and jitter every wait, so sessions
        # limited together don't retry together.
        delay_s = max(retry_wait_seconds(response, backoff=backoff_s), rate_limit_wait)
        entry.next_attempt_at = time.monotonic() + delay_s
        return _PostRetryDecision(
            attempts=entry.attempts,
            delay_s=delay_s,
            exhausted=False,
            permanent=permanent,
        )

    def record_snapshot_failure(
        self,
        key: str,
        *,
        max_attempts: int,
    ) -> _PostRetryDecision:
        """Record a bounded local snapshot failure using the normal backoff."""
        entry = self._entries.get(key)
        if entry is None:
            entry = _PostRetryEntry()
            self._entries[key] = entry
        entry.attempts += 1
        if entry.attempts >= max(1, max_attempts):
            entry.next_attempt_at = time.monotonic()
            return _PostRetryDecision(
                attempts=entry.attempts,
                delay_s=0.0,
                exhausted=True,
                permanent=False,
            )
        exponent = min(max(0, entry.attempts - 1), _HTTP_POST_RETRY_MAX_BACKOFF_EXPONENT)
        delay_s = min(
            self._base_delay_s * (2**exponent),
            self._max_delay_s,
        )
        entry.next_attempt_at = time.monotonic() + delay_s
        return _PostRetryDecision(
            attempts=entry.attempts,
            delay_s=delay_s,
            exhausted=False,
            permanent=False,
        )


@contextlib.asynccontextmanager
async def _forward_progress_timeout(
    client: httpx.AsyncClient,
    deadline_s: float,
) -> AsyncIterator[None]:
    """Cancel a live poll only after ``deadline_s`` without an HTTP response."""
    loop = asyncio.get_running_loop()
    timeout = asyncio.timeout(deadline_s)

    async def _response_received(_response: httpx.Response) -> None:
        with contextlib.suppress(RuntimeError):
            timeout.reschedule(loop.time() + deadline_s)

    response_hooks = client.event_hooks.setdefault("response", [])
    response_hooks.append(_response_received)
    try:
        async with timeout:
            yield
    finally:
        response_hooks.remove(_response_received)


@contextlib.asynccontextmanager
async def _forward_claude_diagnostics(
    bridge_dir: Path,
    session_id: str,
    poll_interval_s: float,
) -> AsyncIterator[Callable[[], FailureContext]]:
    """Follow diagnostics independently of transcript discovery and HTTP progress."""
    if not harness_stderr_capture_enabled():
        yield lambda: {
            "diagnostic_capture_enabled": False,
            "diagnostic_capture_state": "disabled",
        }
        return

    follower = ClaudeDebugLogFollower(bridge_dir)

    def active_session_id() -> str:
        try:
            return read_active_session_id(bridge_dir) or session_id
        except Exception:  # noqa: BLE001 — invalid bridge metadata must not stop diagnostics
            return session_id

    stop = asyncio.Event()
    follower_lock = threading.Lock()

    def run_serialized(operation: Callable[[str], None]) -> None:
        # Cancelling an await cannot stop its worker thread.
        with follower_lock:
            operation(active_session_id())

    async def poll() -> None:
        try:
            while not stop.is_set():
                await asyncio.to_thread(run_serialized, follower.poll)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval_s)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.shield(asyncio.to_thread(run_serialized, follower.close))

    task = asyncio.create_task(poll(), name=f"claude-diagnostics-{session_id}")
    try:
        yield follower.health_snapshot
    finally:
        stop.set()
        # Let an in-flight thread finish before closing its descriptor. A second
        # caller cancellation may return early, but the shielded task still drains.
        try:
            with contextlib.suppress(Exception):
                await asyncio.shield(task)
        except asyncio.CancelledError:
            # A separately cancelled collector must not replace the caller's error.
            if not task.cancelled():
                raise


async def forward_claude_transcript_to_session(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    start_at_end: bool,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
    skip_user_messages: bool = False,
    start_at_offset: int | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
) -> None:
    """
    Tail Claude's JSONL transcript and mirror semantic items into AP.

    This loop is intentionally independent of Claude Channels. It
    runs while the native terminal is attached, watches the transcript
    path reported by Claude hooks, and posts new user text,
    assistant text, tool calls, and tool results as external AP
    conversation items.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers for Omnigent requests. Authorization
        is normally supplied via ``auth`` instead so OAuth tokens are
        refreshed per request; any ``Authorization`` value here is
        overridden by ``auth`` when both are set.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param agent_name: Agent/model name to stamp on mirrored output.
    :param start_at_end: When ``True`` and no prior forward cursor
        exists, start from the current transcript end. This is used
        for reattach so old transcript lines are not duplicated.
        Ignored when *start_at_offset* is set.
    :param start_at_offset: Byte length of a resume prefix this launch
        synthesized, e.g. ``5920``. Preferred over *start_at_end* on the
        cold-resume path: the exact prefix is known before launch, where a
        live end-offset measured after Claude boots can skip a prompt the
        executor injected in the meantime.
    :param poll_interval_s: Seconds between transcript polls.
    :param auth: Optional httpx Auth that mints a fresh bearer token
        per request, e.g. ``_server_auth(profile)`` for a Databricks
        Apps deployment. ``None`` for local servers that don't need
        auth. Required for long-lived remote sessions — Databricks
        OAuth tokens expire after ~1 hour and a static header captured
        at startup would stop authenticating mid-session.
    :returns: Never normally returns; cancel the task to stop it.
    """
    state = _read_forward_state(bridge_dir)
    hook_state: HookForwardState | None = None
    subagent_state = _read_subagent_forward_state(bridge_dir)
    # Live assistant-text streaming. The delta cursor is independent of
    # the transcript/subagent cursors and survives /clear and /fork
    # (the deltas file belongs to the long-lived Claude process). The
    # dedupe ring is per-process and not persisted: the byte offset
    # prevents re-reads on the normal path.
    delta_state = _read_delta_forward_state(bridge_dir)
    seen_delta_keys: dict[tuple[str, int], None] = {}
    # One rate limit applies to every post this forwarder makes, whichever tracker sends it.
    rate_limit_gate = RateLimitGate()
    item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
    status_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
    compaction_retries = _PostRetryTracker()
    subagent_start_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
    subagent_item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
    subagent_status_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
    session_event_batch_capability = _SessionEventBatchCapability()
    delta_batch_capability = _SessionEventBatchCapability()
    subagent_status_capability = _SubagentStatusCapability()
    # Dedupe: Claude rewrites the same usage block every poll until
    # the next assistant entry; only POST on real change. Mutated in
    # place by ``_forward_available_items`` and carried across polls.
    dedupe = _ForwardDedupeState()
    # Size-keyed transcript cost cache for ``_forward_session_cost`` — keeps
    # the per-poll cost reconciliation from re-parsing unchanged transcripts.
    # Reset on /clear and /fork rotations alongside ``dedupe``.
    cost_cache: dict[Path, _TranscriptCostCacheEntry] = {}
    # (mtime_ns, size) of the statusLine shim's raw capture last normalized
    # into context.json (see claude_native_status.sync_raw_status_context).
    status_raw_sig: tuple[int, int] | None = None
    # Per-process latch: once we PATCH the conversation with the
    # Claude-native session id, never PATCH again. Persists for the
    # lifetime of the forwarder task; the server's idempotence handles
    # the rare case where two forwarder processes race the same conv.
    external_session_id_mirrored = False
    # Backoff for transient mirror failures: consecutive failures and the
    # monotonic time before which the mirror is not attempted again.
    external_session_id_failures = 0
    external_session_id_retry_at = 0.0
    # Native task system state: maps and ordered list accumulated from
    # TaskCreated / TaskCompleted / PostToolUse/TaskUpdate hook events.
    # Reset on /clear and /fork rotations alongside other session state.
    task_subjects: dict[str, str] = {}
    task_statuses: dict[str, str] = {}
    task_order: list[str] = []
    subagent_task: asyncio.Task[SubagentForwardState] | None = None
    observer_stderr_offset = 0
    transcript_diagnostics = _TranscriptDiscoveryDiagnostics(started_at=time.monotonic())
    timeout = httpx.Timeout(_POST_TIMEOUT_S)
    subagent_timeout = httpx.Timeout(_SUBAGENT_POST_TIMEOUT_S)
    from omnigent.cli_auth import open_server_client

    async with (
        _forward_claude_diagnostics(bridge_dir, session_id, poll_interval_s) as diagnostic_health,
        open_server_client(
            base_url,
            headers=headers,
            auth=auth,
            timeout=timeout,
            event_dispatcher=event_dispatcher,
        ) as client,
        open_server_client(
            base_url,
            headers=headers,
            auth=auth,
            timeout=subagent_timeout,
            event_dispatcher=event_dispatcher,
        ) as subagent_client,
    ):
        loop_failures = 0
        loop_failure_logged_at = 0.0
        forward_task = asyncio.current_task()
        while True:
            try:
                # A transport cancel scope can consume CancelledError while
                # leaving the caller's cancellation request pending.
                if forward_task is not None and forward_task.cancelling():
                    raise asyncio.CancelledError
                if subagent_task is not None and subagent_task.done():
                    try:
                        subagent_state = subagent_task.result()
                    except Exception:
                        _logger.exception(
                            "Claude child-history worker failed; restarting from its "
                            "durable checkpoint; session=%s",
                            session_id,
                            extra={"session_id": session_id},
                        )
                        subagent_state = await asyncio.to_thread(
                            _read_subagent_forward_state, bridge_dir
                        )
                    subagent_task = None
                async with (
                    contextlib.AsyncExitStack() as read_cycle,
                    _forward_progress_timeout(client, _FORWARD_LOOP_STALL_DEADLINE_S),
                ):
                    read_cycle.enter_context(transcript_read_cycle(bridge_dir))
                    current_session_id = read_active_session_id(bridge_dir) or session_id
                    observer_stderr_offset = await asyncio.to_thread(
                        _log_new_observer_hook_stderr,
                        bridge_dir=bridge_dir,
                        session_id=current_session_id,
                        byte_offset=observer_stderr_offset,
                    )
                    if hook_state is None:
                        hook_state = await _ensure_hook_state(
                            bridge_dir,
                            start_at_end=start_at_end,
                            session_id=current_session_id,
                        )
                    rotation = await _maybe_rotate_session_on_clear(
                        client=client,
                        session_id=current_session_id,
                        bridge_dir=bridge_dir,
                        state=hook_state,
                    )
                    if rotation is not None:
                        await _cancel_subagent_forward_task(subagent_task)
                        subagent_task = None
                        # Tell the superseded (old) conversation it was cleared:
                        # persist a notice linking to the rotated-to session and
                        # emit a live redirect event. Use the loop's ``session_id``
                        # (the session being forwarded BEFORE this poll), NOT
                        # ``current_session_id``: when the hook rotated the bridge's
                        # active session synchronously, ``current_session_id`` already
                        # reads the NEW id, whereas ``session_id`` is not reassigned
                        # to ``rotation`` until below. The call is fully best-effort
                        # (swallows its own errors) so the state reset below always
                        # runs.
                        await _post_clear_supersession(
                            client,
                            old_session_id=session_id,
                            new_session_id=rotation,
                            agent_name=agent_name,
                        )
                        session_id = rotation
                        state = None
                        hook_state = None
                        # After a /clear or /fork the parent now resolves
                        # to a new ``<session_uuid>/subagents/`` directory
                        # on disk, so old sub-agent entries are dead. Drop
                        # them; the watcher will rediscover any new ones
                        # under the rotated session's dir.
                        subagent_state = SubagentForwardState(subagents={})
                        await _write_subagent_forward_state_async(bridge_dir, subagent_state)
                        item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        status_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        compaction_retries = _PostRetryTracker()
                        subagent_start_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        subagent_item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        subagent_status_retries = _PostRetryTracker(
                            rate_limit_gate=rate_limit_gate
                        )
                        external_session_id_mirrored = False
                        external_session_id_failures = 0
                        external_session_id_retry_at = 0.0
                        task_subjects = {}
                        task_statuses = {}
                        task_order = []
                        transcript_diagnostics = _TranscriptDiscoveryDiagnostics(
                            started_at=time.monotonic()
                        )
                        # A rotated session is a fresh dedupe context — reseed
                        # so the new session's first model observation doesn't
                        # post against the prior session's baseline.
                        dedupe = _ForwardDedupeState()
                        # The rotated session resolves to a new transcript +
                        # subagents/ dir, so prior cost entries are dead; drop
                        # them so cost is recomputed fresh for the new session.
                        cost_cache = {}
                        await asyncio.sleep(poll_interval_s)
                        continue
                    rotation = await _maybe_rotate_session_on_fork(
                        client=client,
                        session_id=current_session_id,
                        bridge_dir=bridge_dir,
                        state=hook_state,
                    )
                    if rotation is not None:
                        await _cancel_subagent_forward_task(subagent_task)
                        subagent_task = None
                        session_id = rotation
                        state = None
                        hook_state = None
                        # After a /clear or /fork the parent now resolves
                        # to a new ``<session_uuid>/subagents/`` directory
                        # on disk, so old sub-agent entries are dead. Drop
                        # them; the watcher will rediscover any new ones
                        # under the rotated session's dir.
                        subagent_state = SubagentForwardState(subagents={})
                        await _write_subagent_forward_state_async(bridge_dir, subagent_state)
                        item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        status_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        compaction_retries = _PostRetryTracker()
                        subagent_start_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        subagent_item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                        subagent_status_retries = _PostRetryTracker(
                            rate_limit_gate=rate_limit_gate
                        )
                        external_session_id_mirrored = False
                        external_session_id_failures = 0
                        external_session_id_retry_at = 0.0
                        task_subjects = {}
                        task_statuses = {}
                        task_order = []
                        transcript_diagnostics = _TranscriptDiscoveryDiagnostics(
                            started_at=time.monotonic()
                        )
                        # A rotated session is a fresh dedupe context — reseed
                        # so the new session's first model observation doesn't
                        # post against the prior session's baseline.
                        dedupe = _ForwardDedupeState()
                        # The rotated session resolves to a new transcript +
                        # subagents/ dir, so prior cost entries are dead; drop
                        # them so cost is recomputed fresh for the new session.
                        cost_cache = {}
                        await asyncio.sleep(poll_interval_s)
                        continue
                    if (
                        not external_session_id_mirrored
                        and time.monotonic() >= external_session_id_retry_at
                    ):
                        mirror_outcome = await _maybe_mirror_external_session_id(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                        )
                        if mirror_outcome is True:
                            external_session_id_mirrored = True
                        elif mirror_outcome is False:
                            external_session_id_failures += 1
                            external_session_id_retry_at = time.monotonic() + min(
                                _EXTERNAL_SESSION_ID_RETRY_BASE_S
                                * 2 ** min(external_session_id_failures - 1, 16),
                                _EXTERNAL_SESSION_ID_RETRY_MAX_S,
                            )
                    # Normalize the statusLine shim's raw capture into
                    # context.json (one stat when nothing changed).
                    status_raw_sig = sync_raw_status_context(bridge_dir, status_raw_sig)
                    transcript_path = read_transcript_path(bridge_dir)
                    _observe_transcript_discovery(
                        bridge_dir=bridge_dir,
                        session_id=current_session_id,
                        transcript_path=transcript_path,
                        diagnostics=transcript_diagnostics,
                    )
                    if (
                        transcript_path is not None
                        and _transcript_shape(
                            transcript_path,
                            *(
                                (root,)
                                if (root := sandboxed_transcript_root(bridge_dir)) is not None
                                else ()
                            ),
                        )
                        == _TRANSCRIPT_UNUSABLE
                    ):
                        # Reads of an unusable transcript would raise and restart this
                        # loop, so the poll forwards hook records and the model only; the
                        # saved transcript cursor is left untouched for when the file is usable.
                        hook_state = await _forward_available_status_events(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            state=hook_state,
                            retry_tracker=status_retries,
                            compaction_retry_tracker=compaction_retries,
                            dedupe=dedupe,
                            task_subjects=task_subjects,
                            task_statuses=task_statuses,
                            task_order=task_order,
                            response_id=state.current_response_id if state is not None else None,
                            diagnostic_health=diagnostic_health,
                            hooks_cutoff_byte_offset=None,
                        )
                        await _forward_model_from_status(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            dedupe=dedupe,
                            rate_limit_gate=rate_limit_gate,
                        )
                    elif transcript_path is not None:
                        state = await _ensure_state_for_transcript(
                            bridge_dir=bridge_dir,
                            state=state,
                            transcript_path=transcript_path,
                            start_at_end=start_at_end,
                            session_id=current_session_id,
                            start_at_offset=start_at_offset,
                        )
                        transcript_root = sandboxed_transcript_root(bridge_dir)
                        hooks_cutoff_byte_offset, snapshot_end = await asyncio.to_thread(
                            _poll_snapshot,
                            bridge_dir / _HOOKS_FILE,
                            transcript_path,
                            transcript_root,
                        )
                        if state.byte_offset is not None:
                            # Nothing is forwarded past what the rewind checks looked at; a
                            # larger backlog drains over the next polls.
                            clipped_end = await asyncio.to_thread(
                                examined_end,
                                transcript_path,
                                cursor=state.byte_offset,
                                end=snapshot_end,
                                transcript_root=transcript_root,
                            )
                            if clipped_end < snapshot_end and hook_state is not None:
                                # A Stop must not outrun the replies left for the next poll.
                                hooks_cutoff_byte_offset = hook_state.byte_offset
                            snapshot_end = clipped_end
                        if dedupe.old_session_release is not None:
                            await _retry_old_session_release(client, dedupe)
                        rotation: str | None = None
                        rewind_plan: _RewindPlan | None = None
                        if dedupe.rewind_halted is not None:
                            # Nothing is acted on or forwarded until the halt is cleared.
                            pass
                        elif dedupe.rewind_retry is not None:
                            # A rate limit stopped this rewind before anything moved.
                            rewind_plan = dedupe.rewind_retry.plan
                        else:
                            rewind_plan = await _plan_session_rewind(
                                state=state,
                                dedupe=dedupe,
                                agent_name=agent_name,
                                snapshot_end=snapshot_end,
                                transcript_root=transcript_root,
                            )
                        if rewind_plan is not None:
                            if state.byte_offset is not None and (
                                state.byte_offset < rewind_plan.resume_offset
                            ):
                                # What the old branch wrote before the rewind stays with
                                # the old session.
                                state = await _forward_available_items(
                                    client=client,
                                    session_id=current_session_id,
                                    bridge_dir=bridge_dir,
                                    agent_name=agent_name,
                                    state=state,
                                    retry_tracker=item_retries,
                                    compaction_retry_tracker=compaction_retries,
                                    skip_user_messages=skip_user_messages,
                                    dedupe=dedupe,
                                    batch_capability=session_event_batch_capability,
                                    end_offset=rewind_plan.resume_offset,
                                    rewind_old_branch=True,
                                )
                            if (
                                state.byte_offset is not None
                                and state.byte_offset < rewind_plan.resume_offset
                            ):
                                # Not all of it went up yet; the next poll plans again.
                                await asyncio.sleep(poll_interval_s)
                                continue
                            rotation = await _rotate_session_for_rewind(
                                client=client,
                                session_id=current_session_id,
                                bridge_dir=bridge_dir,
                                plan=rewind_plan,
                                dedupe=dedupe,
                                agent_name=agent_name,
                            )
                        if rotation is not None:
                            await _cancel_subagent_forward_task(subagent_task)
                            subagent_task = None
                            session_id = rotation
                            state = None
                            # The transcript is unchanged, so sub-agent state stays as is.
                            item_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                            status_retries = _PostRetryTracker(rate_limit_gate=rate_limit_gate)
                            compaction_retries = _PostRetryTracker()
                            external_session_id_mirrored = False
                            external_session_id_failures = 0
                            external_session_id_retry_at = 0.0
                            task_subjects = {}
                            task_statuses = {}
                            task_order = []
                            # The fork is a fresh dedupe context: its first usage, model
                            # and cost observations must post against no baseline.
                            old_release = dedupe.old_session_release
                            dedupe = _ForwardDedupeState()
                            dedupe.old_session_release = old_release
                            cost_cache = {}
                            await asyncio.sleep(poll_interval_s)
                            continue
                        if dedupe.rewind_halted is not None or dedupe.rewind_retry is not None:
                            # The move is unfinished or unconfirmed, so anything forwarded now
                            # could be posted to the session the rewind branched away from.
                            await asyncio.sleep(poll_interval_s)
                            continue
                        # Read deltas first for the lowest-latency preview. The
                        # runtime reconciler handles either delta/item order.
                        delta_state = await _forward_available_deltas(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            state=delta_state,
                            seen_keys=seen_delta_keys,
                            batch_capability=delta_batch_capability,
                            rate_limit_gate=rate_limit_gate,
                        )
                        # Mint a pending token for any PreCompact that first
                        # became visible THIS poll, before the transcript items
                        # phase (which consumes the isCompactSummary completion
                        # record) runs — else a PreCompact + summary landing in
                        # the same poll would lose the boundary. Cursor-keyed, so
                        # the main hook phase below does not re-mint.
                        await _prescan_precompact_edges(bridge_dir, hook_state)
                        state = await _forward_available_items(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            agent_name=agent_name,
                            state=state,
                            retry_tracker=item_retries,
                            compaction_retry_tracker=compaction_retries,
                            skip_user_messages=skip_user_messages,
                            dedupe=dedupe,
                            batch_capability=session_event_batch_capability,
                            end_offset=snapshot_end,
                        )
                        hook_state = await _forward_available_status_events(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            state=hook_state,
                            retry_tracker=status_retries,
                            compaction_retry_tracker=compaction_retries,
                            dedupe=dedupe,
                            task_subjects=task_subjects,
                            task_statuses=task_statuses,
                            task_order=task_order,
                            # The turn-end edges (Stop→idle / StopFailure→failed)
                            # carry the turn's response id so ap-web can CLOSE the
                            # streaming ``activeResponse`` opened by the turn-start
                            # ``running`` edge. The transcript forwarder ran just
                            # above, so ``state.current_response_id`` is the active
                            # turn's id.
                            response_id=state.current_response_id,
                            diagnostic_health=diagnostic_health,
                            hooks_cutoff_byte_offset=hooks_cutoff_byte_offset,
                        )
                        # Deferred ``/compact``-refusal dismissal: runs AFTER
                        # the hook phase so the ``failed`` post always follows
                        # the ``PreCompact`` ``in_progress`` that raised the
                        # spinner, even when both land in this same poll. Scoped
                        # to the refused compaction's own seq and consumed here
                        # (one-shot, cleared unconditionally) so a stale arm can
                        # never dismiss a later genuine compaction's spinner or
                        # discard its boundary token.
                        if dedupe.pending_compaction_dismiss_seq is not None:
                            dismiss_seq = dedupe.pending_compaction_dismiss_seq
                            dedupe.pending_compaction_dismiss_seq = None
                            await _maybe_dismiss_stranded_compaction_spinner(
                                client,
                                session_id=current_session_id,
                                bridge_dir=bridge_dir,
                                seq=dismiss_seq,
                            )
                        # Child history is an independent lane: a large backlog
                        # must never delay the next parent delta/transcript poll.
                        if subagent_task is None:
                            subagent_state = await asyncio.to_thread(
                                _read_subagent_forward_state, bridge_dir
                            )
                            subagent_task = asyncio.create_task(
                                asyncio.wait_for(
                                    _forward_available_subagents(
                                        client=subagent_client,
                                        parent_session_id=current_session_id,
                                        bridge_dir=bridge_dir,
                                        transcript_path=transcript_path,
                                        state=subagent_state,
                                        agent_name=agent_name,
                                        start_retry_tracker=subagent_start_retries,
                                        item_retry_tracker=subagent_item_retries,
                                        status_retry_tracker=subagent_status_retries,
                                        batch_capability=session_event_batch_capability,
                                        status_capability=subagent_status_capability,
                                    ),
                                    timeout=_FORWARD_LOOP_STALL_DEADLINE_S,
                                ),
                                name=f"claude-child-history-{current_session_id}",
                            )
                        # Cost uses the latest completed child scan. A running
                        # history scan checkpoints its cursor independently.
                        await _forward_session_cost(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            parent_transcript_path=transcript_path,
                            subagent_state=subagent_state,
                            dedupe=dedupe,
                            cost_cache=cost_cache,
                        )
                        # Mirror the live statusLine model EVERY poll (not just
                        # when a turn produced new transcript items, which
                        # _forward_available_items early-returns without). This
                        # propagates an in-pane /model switch to model_override
                        # before the user's next message, so model-gated policies
                        # (cost-budget hard cap) no longer lag a switch by one turn.
                        await _forward_model_from_status(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            dedupe=dedupe,
                            rate_limit_gate=rate_limit_gate,
                        )
                        # Pane-only signals share one throttled capture.
                        await _forward_pane_signals(
                            client=client,
                            session_id=current_session_id,
                            bridge_dir=bridge_dir,
                            dedupe=dedupe,
                            response_id=state.current_response_id,
                            rate_limit_gate=rate_limit_gate,
                        )
            except asyncio.CancelledError:
                await _cancel_subagent_forward_task(subagent_task)
                raise
            except TimeoutError:
                # Every parent HTTP response pushes the deadline forward, so
                # this is a true no-progress stall rather than a healthy drain.
                _logger.warning(
                    "Claude transcript forwarder made no live progress for %.0fs; "
                    "cancelled the stalled await and resuming; session=%s",
                    _FORWARD_LOOP_STALL_DEADLINE_S,
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            except Exception:
                loop_failures += 1
                now = time.monotonic()
                if (
                    loop_failures == 1
                    or now - loop_failure_logged_at >= _LOOP_FAILURE_LOG_INTERVAL_S
                ):
                    loop_failure_logged_at = now
                    _logger.exception(
                        "Claude transcript forwarder loop failed; session=%s failures=%d",
                        session_id,
                        loop_failures,
                        extra={"session_id": session_id},
                    )
            else:
                if loop_failures:
                    _logger.info(
                        "Claude transcript forwarder loop recovered after %d failures; session=%s",
                        loop_failures,
                        session_id,
                        extra={"session_id": session_id},
                    )
                loop_failures = 0
            try:
                await asyncio.sleep(_loop_retry_delay_s(poll_interval_s, loop_failures))
            except asyncio.CancelledError:
                await _cancel_subagent_forward_task(subagent_task)
                raise


def _loop_retry_delay_s(poll_interval_s: float, consecutive_failures: int) -> float:
    """
    Return how long the forwarder loop sleeps before its next poll.

    :param poll_interval_s: The configured delay between healthy polls.
    :param consecutive_failures: Polls that have failed in a row.
    :returns: ``poll_interval_s`` while healthy, then doubling per failure
        up to :data:`_LOOP_FAILURE_MAX_BACKOFF_S`.
    """
    if consecutive_failures <= 0:
        return poll_interval_s
    backoff_s = poll_interval_s * 2 ** min(consecutive_failures, 16)
    return min(backoff_s, max(poll_interval_s, _LOOP_FAILURE_MAX_BACKOFF_S))


def _subagents_dir_for_transcript(transcript_path: Path) -> Path:
    """
    Resolve the on-disk ``subagents/`` directory for a Claude session.

    Claude Code writes each Task-tool sub-agent's transcript to
    ``~/.claude/projects/<encoded>/<session>/subagents/agent-*.jsonl``
    where ``<session>`` matches the parent transcript's filename stem.
    The parent transcript itself lives at
    ``~/.claude/projects/<encoded>/<session>.jsonl`` alongside that
    directory.

    :param transcript_path: Parent's transcript JSONL,
        e.g. ``"~/.claude/projects/-Users-x-repo/85a2b8ac.jsonl"``.
    :returns: Path to the parent's ``subagents/`` directory (may not
        exist yet — caller is responsible for handling the "no
        sub-agents have been spawned yet" case).
    """
    return transcript_path.parent / transcript_path.stem / "subagents"


def _read_subagent_forward_state(bridge_dir: Path) -> SubagentForwardState:
    """
    Read the sub-agent forwarder's durable cursor map.

    Returns an empty state when no file has been persisted yet (the
    first time the watcher runs for this bridge directory). Malformed
    JSON / corrupt rows are treated as empty so a botched write can't
    permanently wedge the watcher.

    :param bridge_dir: Native Claude bridge directory.
    :returns: A :class:`SubagentForwardState`, possibly empty.
    """
    try:
        raw = json.loads((bridge_dir / _SUBAGENT_STATE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return SubagentForwardState(subagents={})
    if not isinstance(raw, dict):
        return SubagentForwardState(subagents={})
    subagents_raw = raw.get("subagents", {})
    if not isinstance(subagents_raw, dict):
        return SubagentForwardState(subagents={})
    entries: dict[str, SubagentEntry] = {}
    for subagent_id, row in subagents_raw.items():
        if not isinstance(subagent_id, str) or not isinstance(row, dict):
            continue
        child_id = row.get("child_conversation_id")
        parent_subagent_id = row.get("parent_subagent_id")
        byte_offset = row.get("byte_offset", 0)
        seen_source_ids = row.get("seen_source_ids", [])
        last_activity_ts = row.get("last_activity_ts")
        last_status = row.get("last_status")
        # Empty string is a valid parked sentinel written by
        # ``_forward_available_subagents`` after the start POST exhausts
        # its permanent-failure budget. Preserving it across restarts is
        # what keeps the parked sub-agent from being retried.
        if not isinstance(child_id, str):
            continue
        parked_by_run = row.get("parked_by_run")
        if not isinstance(parked_by_run, str):
            parked_by_run = None
        if child_id == "" and parked_by_run not in (None, _FORWARDER_RUN_ID):
            # Given up after its retry budget by an earlier run, not rejected: try it again.
            continue
        if parent_subagent_id is not None and not isinstance(parent_subagent_id, str):
            parent_subagent_id = None
        if not isinstance(byte_offset, int) or byte_offset < 0:
            byte_offset = 0
        if not isinstance(seen_source_ids, list) or not all(
            isinstance(source_id, str) for source_id in seen_source_ids
        ):
            seen_source_ids = []
        if last_activity_ts is not None and not isinstance(last_activity_ts, (int, float)):
            last_activity_ts = None
        if last_status is not None and not isinstance(last_status, str):
            last_status = None
        entries[subagent_id] = SubagentEntry(
            subagent_id=subagent_id,
            child_conversation_id=child_id,
            parent_subagent_id=parent_subagent_id,
            byte_offset=byte_offset,
            seen_source_ids=tuple(seen_source_ids),
            last_activity_ts=last_activity_ts,
            last_status=last_status,
            delivery_error=(
                row.get("delivery_error") if isinstance(row.get("delivery_error"), str) else None
            ),
            mid_turn=row.get("mid_turn") is True,
            observed_model=concrete_reported_model(row.get("observed_model")),
            posted_model=concrete_reported_model(row.get("posted_model")),
            parked_by_run=parked_by_run,
        )
    return SubagentForwardState(subagents=entries)


def _write_subagent_forward_state(bridge_dir: Path, state: SubagentForwardState) -> None:
    """
    Write the sub-agent forwarder's cursor map to disk atomically.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor map to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "subagents": {
            entry.subagent_id: {
                "child_conversation_id": entry.child_conversation_id,
                "parent_subagent_id": entry.parent_subagent_id,
                "byte_offset": entry.byte_offset,
                "seen_source_ids": list(entry.seen_source_ids),
                "last_activity_ts": entry.last_activity_ts,
                "last_status": entry.last_status,
                "delivery_error": entry.delivery_error,
                "mid_turn": entry.mid_turn,
                "observed_model": entry.observed_model,
                "posted_model": entry.posted_model,
                "parked_by_run": entry.parked_by_run,
            }
            for entry in state.subagents.values()
        },
        "updated_at": time.time(),
    }
    _write_json_atomic(bridge_dir / _SUBAGENT_STATE_FILE, payload)


async def _write_subagent_forward_state_async(
    bridge_dir: Path,
    state: SubagentForwardState,
) -> None:
    """
    Persist sub-agent state without blocking the asyncio event loop.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor map to persist.
    :returns: None.
    """
    await asyncio.to_thread(_write_subagent_forward_state, bridge_dir, state)


def _parse_json_response(resp: httpx.Response, *, context: str) -> dict[str, object]:
    """
    Parse an Omnigent JSON response, failing loudly on a non-JSON body.

    The forwarder calls ``resp.json()`` on Sessions API responses after
    ``resp.raise_for_status()``. That guards non-2xx statuses but not a
    2xx body that simply is not JSON: an auth or proxy layer in front of
    the server — most commonly an expired Databricks Apps OAuth session —
    can serve an HTML login or error page with a 200 status. A bare
    ``resp.json()`` then raises an opaque ``json.JSONDecodeError``
    ("Expecting value: line 1 column 1 (char 0)") with no hint that the
    body was HTML, and the forwarder supervisor turns that into a silent
    restart loop. This wrapper re-raises with the response content type
    and a body snippet so the cause is obvious in logs.

    :param resp: HTTP response whose body is expected to be JSON.
    :param context: Short request description for the error message,
        e.g. ``"session conv_abc123 snapshot"``.
    :returns: The parsed JSON object.
    :raises RuntimeError: If the response body is not valid JSON or is not an object.
    """
    try:
        payload: object = resp.json()
    except ValueError as exc:
        content_type = resp.headers.get("content-type") or "<unknown>"
        snippet = " ".join(resp.text[:200].split())
        raise RuntimeError(
            f"{context} returned a non-JSON body (content-type "
            f"{content_type!r}); an auth or proxy page was likely served "
            f"instead of the API response (e.g. an expired login session). "
            f"Body starts with: {snippet!r}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{context} returned JSON that was not an object")
    return {str(key): value for key, value in payload.items()}


async def _post_external_subagent_start(
    client: httpx.AsyncClient,
    *,
    parent_session_id: str,
    subagent_id: str,
    agent_type: str,
    description: str,
    tool_use_id: str | None,
) -> str:
    """
    POST ``external_subagent_start`` to the Omnigent server and return the
    minted child Conversation id.

    :param client: Omnigent HTTP client.
    :param parent_session_id: Parent (claude-native) conversation id,
        e.g. ``"conv_parent987"``.
    :param subagent_id: Stable Claude-side identifier read from
        ``agent-<id>.meta.json``'s filename, e.g.
        ``"a5c7effac5a9a35ab"``.
    :param agent_type: Claude sub-agent type from the meta file,
        e.g. ``"Explore"``.
    :param description: Free-form description from the meta file,
        e.g. ``"Investigate web UI session data flow"``.
    :param tool_use_id: Spawning ``Agent`` / ``Task`` call id, or ``None``
        for a forked slash command that has no tool call.
    :returns: The Omnigent child conversation id, e.g. ``"conv_child456"``.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    :raises KeyError: If the server response is missing
        ``child_session_id`` — indicates a server/forwarder version
        mismatch and is unrecoverable for this sub-agent.
    :raises RuntimeError: If the server response body is not JSON.
    """
    resp = await client.post(
        f"/v1/sessions/{parent_session_id}/events",
        json={
            "type": "external_subagent_start",
            "data": {
                "subagent_id": subagent_id,
                "agent_type": agent_type,
                "description": description,
                **({"tool_use_id": tool_use_id} if tool_use_id is not None else {}),
            },
        },
    )
    if (
        tool_use_id is None
        and resp.status_code == 400
        and "external_subagent_start requires non-empty data.tool_use_id" in resp.text
    ):
        # Keep the child retryable until an older server supports command spawns.
        raise httpx.HTTPError(
            "Omnigent server needs an upgrade to register Claude sub-agents without "
            "tool-use IDs; retrying after backoff"
        )
    resp.raise_for_status()
    body = _parse_json_response(resp, context=f"sub-agent start for {parent_session_id!r}")
    child_session_id = body.get("child_session_id")
    if not isinstance(child_session_id, str) or not child_session_id:
        raise KeyError("child_session_id")
    return child_session_id


class _SubagentMeta(TypedDict):
    """Validated Claude metadata, including optional native spawn ancestry."""

    agentType: str
    description: str
    toolUseId: NotRequired[str]
    parentAgentId: NotRequired[str]
    spawnDepth: NotRequired[int]


def _read_subagent_meta(
    meta_path: Path, transcript_root: Path | None = None
) -> _SubagentMeta | None:
    """
    Read a Claude sub-agent's ``.meta.json`` file, validating the
    fields the forwarder needs.

    Returns ``None`` (rather than raising) when the file is missing
    or malformed so the watcher can skip it gracefully and try again
    on the next tick.

    :param meta_path: Path to ``agent-<id>.meta.json``.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: Validated display and ancestry fields, or ``None`` when the
        file is malformed or has neither a spawn call nor explicit ancestry.
    """
    try:
        if transcript_root is None:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        else:
            with open_transcript(meta_path, transcript_root) as handle:
                raw = json.loads(handle.read().decode("utf-8", errors="replace"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(raw, dict):
        return None
    agent_type = raw.get("agentType")
    description = raw.get("description")
    if not isinstance(agent_type, str) or not agent_type:
        return None
    if not isinstance(description, str):
        return None
    meta: _SubagentMeta = {"agentType": agent_type, "description": description}
    if "toolUseId" in raw:
        tool_use_id = raw["toolUseId"]
        if not isinstance(tool_use_id, str) or not tool_use_id:
            return None
        meta["toolUseId"] = tool_use_id
    if "spawnDepth" in raw:
        spawn_depth = raw["spawnDepth"]
        if type(spawn_depth) is not int or spawn_depth < 1:
            return None
        meta["spawnDepth"] = spawn_depth
    if "parentAgentId" in raw:
        parent_agent_id = raw["parentAgentId"]
        if (
            not isinstance(parent_agent_id, str)
            or not parent_agent_id
            or parent_agent_id == _subagent_id_from_meta_path(meta_path)
            or meta.get("spawnDepth") == 1
        ):
            return None
        meta["parentAgentId"] = parent_agent_id
    if "toolUseId" not in meta and "parentAgentId" not in meta and meta.get("spawnDepth") != 1:
        return None
    return meta


def _external_conversation_item_event(item: ClaudeTranscriptItem) -> dict[str, object]:
    """Convert one parsed transcript item to the existing event shape."""
    return {
        "type": "external_conversation_item",
        "data": {
            "source_id": item.source_id,
            "item_type": item.item_type,
            "item_data": item.data,
            "response_id": item.response_id,
            **(
                {"subagent_return_id": item.subagent_return_id}
                if item.subagent_return_id is not None
                else {}
            ),
            **({"agent_message_candidate": True} if item.agent_message_candidate else {}),
        },
    }


def _encoded_subagent_batch(items: Sequence[_PendingSubagentItem]) -> bytes:
    """Encode pending items using the exact bytes sent over HTTP."""
    return encode_session_event_batch(
        [_external_conversation_item_event(entry.item) for entry in items]
    )


def _string_paths(value: object, path: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
    """Find free-text strings that are safe to truncate in an item payload."""
    paths: list[tuple[str | int, ...]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"type", "role"}:
                continue
            paths.extend(_string_paths(child, (*path, key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            paths.extend(_string_paths(child, (*path, index)))
    elif isinstance(value, str):
        field_name = next((part for part in reversed(path) if isinstance(part, str)), None)
        if field_name in _TRUNCATABLE_SUBAGENT_FIELDS:
            paths.append(path)
    return paths


def _value_at_path(value: object, path: tuple[str | int, ...]) -> object:
    """Read a nested dict/list value."""
    current = value
    for part in path:
        current = current[part]  # type: ignore[index]
    return current


def _set_value_at_path(value: object, path: tuple[str | int, ...], replacement: str) -> None:
    """Replace a nested dict/list string in a copied payload."""
    current = value
    for part in path[:-1]:
        current = current[part]  # type: ignore[index]
    current[path[-1]] = replacement  # type: ignore[index]


def _truncated_batch_field(
    original: str,
    *,
    keep_bytes: int,
    field_name: str | int,
) -> str:
    """Build a UTF-8-safe truncation value for an oversized item field."""
    encoded = original.encode("utf-8")
    prefix = encoded[:keep_bytes].decode("utf-8", errors="ignore")
    kept = len(prefix.encode("utf-8"))
    omitted = len(encoded) - kept
    if field_name == "arguments":
        return json.dumps(
            {
                "_omnigent_truncated": True,
                "original_bytes": len(encoded),
                "omitted_bytes": omitted,
                "preview": prefix,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    notice = f"[content truncated by omnigent: {omitted} of {len(encoded)} bytes omitted]"
    return f"{prefix}\n\n{notice}"


def _fit_subagent_item(entry: _PendingSubagentItem) -> _PendingSubagentItem:
    """Truncate a pathological item, or mark it for local dead-lettering."""
    if len(_encoded_subagent_batch([entry])) <= MAX_SUBAGENT_EVENT_BATCH_BYTES:
        return entry

    working_data = copy.deepcopy(entry.item.data)
    paths = sorted(
        _string_paths(working_data),
        key=lambda path: len(str(_value_at_path(working_data, path)).encode("utf-8")),
        reverse=True,
    )
    for path in paths:
        original = _value_at_path(working_data, path)
        if not isinstance(original, str):
            continue
        encoded = original.encode("utf-8")
        low = 0
        high = len(encoded)
        best: _PendingSubagentItem | None = None
        while low <= high:
            midpoint = (low + high) // 2
            candidate_data = copy.deepcopy(working_data)
            _set_value_at_path(
                candidate_data,
                path,
                _truncated_batch_field(
                    original,
                    keep_bytes=midpoint,
                    field_name=path[-1],
                ),
            )
            candidate = replace(entry, item=replace(entry.item, data=candidate_data))
            if len(_encoded_subagent_batch([candidate])) <= MAX_SUBAGENT_EVENT_BATCH_BYTES:
                best = candidate
                low = midpoint + 1
            else:
                high = midpoint - 1
        if best is not None:
            return best
        _set_value_at_path(
            working_data,
            path,
            _truncated_batch_field(original, keep_bytes=0, field_name=path[-1]),
        )
    return replace(
        entry,
        drop_reason="encoded event exceeds 5 MiB and contains no truncatable text",
    )


def _partition_subagent_batches(
    items: Sequence[_PendingSubagentItem],
) -> list[list[_PendingSubagentItem]]:
    """Partition items by count and exact encoded request-body bytes."""
    batches: list[list[_PendingSubagentItem]] = []
    current: list[_PendingSubagentItem] = []
    current_bytes = 2  # JSON array brackets.
    for raw_entry in items:
        entry = _fit_subagent_item(raw_entry)
        if entry.drop_reason is not None:
            if current:
                batches.append(current)
            batches.append([entry])
            current = []
            current_bytes = 2
            continue

        event_bytes = len(_encoded_subagent_batch([entry])) - 2
        separator_bytes = 1 if current else 0
        if current and (
            len(current) >= MAX_SESSION_EVENT_BATCH_EVENTS
            or current_bytes + separator_bytes + event_bytes > MAX_SUBAGENT_EVENT_BATCH_BYTES
        ):
            batches.append(current)
            current = [entry]
            current_bytes = 2 + event_bytes
        else:
            current.append(entry)
            current_bytes += separator_bytes + event_bytes
    if current:
        batches.append(current)
    return batches


def _leaves_turn_open(item: ClaudeTranscriptItem, *, open_before: bool) -> bool:
    """Whether a child's turn is still open after this item.

    Assistant text, a handback, and an interrupt end it; a tool result and a
    hook-blocked message keep the state set before them.
    """
    if item.item_type == "function_call_output" or (
        item.item_type == "error" and item.data.get("code") == AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE
    ):
        return open_before
    if item.item_type == "function_call":
        return item.data.get("name") != _SUBAGENT_HANDBACK_TOOL
    if item.item_type != "message":
        return True
    if item.data.get("role") == "assistant":
        return False
    content = item.data.get("content")
    return not (
        isinstance(content, list)
        and any(
            isinstance(block, dict)
            and str(block.get("text", "")).startswith(_SUBAGENT_INTERRUPT_PREFIX)
            for block in content
        )
    )


def _pending_items_from_records(
    result: TranscriptReadResult,
    seen: set[str],
    starting_offset: int,
) -> tuple[list[_PendingSubagentItem], int]:
    """Flatten unseen record items while retaining safe byte checkpoints."""
    pending: list[_PendingSubagentItem] = []
    safe_offset = starting_offset
    for record in result.record_items:
        unseen = [item for item in record.items if item.source_id not in seen]
        if unseen:
            pending.extend(_PendingSubagentItem(item=item) for item in unseen)
            pending[-1] = replace(pending[-1], checkpoint_after=record.next_byte_offset)
        elif pending:
            pending[-1] = replace(pending[-1], checkpoint_after=record.next_byte_offset)
        else:
            safe_offset = record.next_byte_offset
    return pending, safe_offset


async def _post_external_conversation_item_batch(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    items: Sequence[_PendingSubagentItem],
) -> None:
    """Post and validate one array of source-keyed child transcript items."""
    encoded = _encoded_subagent_batch(items)
    if len(encoded) > MAX_SUBAGENT_EVENT_BATCH_BYTES:
        raise ValueError("encoded session event batch exceeds the 5 MiB forwarder limit")
    for entry in items:
        _log_transcript_failure(session_id, entry.item)
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        content=encoded,
        headers={"content-type": "application/json"},
    )
    response.raise_for_status()
    try:
        acknowledgements = response.json()
    except ValueError as exc:
        raise httpx.HTTPError("session event batch response was not JSON") from exc
    if not isinstance(acknowledgements, list) or len(acknowledgements) != len(items):
        raise httpx.HTTPError("session event batch response omitted acknowledgements")
    if any(
        not isinstance(row, dict) or not isinstance(row.get("item_id"), str)
        for row in acknowledgements
    ):
        raise httpx.HTTPError("session event batch response contained an invalid acknowledgement")


def _capped_for_upload(item: ClaudeTranscriptItem) -> ClaudeTranscriptItem:
    """Return ``item`` as the per-item post uploads it, with a tool result's output capped."""
    if item.item_type == "function_call_output" and isinstance(
        output := item.data.get("output"), str
    ):
        return replace(item, data={**item.data, "output": cap_tool_output(output)})
    return item


async def _post_external_conversation_items(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    items: Sequence[_PendingSubagentItem],
    batch_capability: _SessionEventBatchCapability,
) -> None:
    """Post a child batch, falling back when an older server rejects arrays."""

    async def _post_individually() -> None:
        for entry in items:
            await _post_external_conversation_item(
                client,
                session_id=session_id,
                item=entry.item,
            )

    if batch_capability.supported is False:
        await _post_individually()
        return
    try:
        await _post_external_conversation_item_batch(
            client,
            session_id=session_id,
            items=items,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 422:
            raise
        # Servers predating event arrays validate this route as one
        # SessionEventInput and reject a top-level list with 422.
        if batch_capability.supported is not False:
            _logger.info(
                "Omnigent server does not accept session event arrays; "
                "forwarding child transcript items individually"
            )
        batch_capability.supported = False
        await _post_individually()
    else:
        # Do not overwrite False: another concurrent request may already have
        # reached an old server while this request was in flight.
        if batch_capability.supported is None:
            batch_capability.supported = True


def _contained_transcript_size(path: Path, transcript_root: Path | None) -> int | None:
    """Size of a sub-agent transcript, or ``None`` when it's missing or outside its root."""
    if transcript_root is not None and contained_transcript_path(path, transcript_root) is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


async def _forward_one_subagent(
    *,
    client: httpx.AsyncClient,
    parent_session_id: str,
    bridge_dir: Path,
    subagents_dir: Path,
    entry: SubagentEntry,
    agent_name: str,
    checkpoint: _SubagentStateCheckpoint,
    item_retry_tracker: _PostRetryTracker,
    status_retry_tracker: _PostRetryTracker,
    batch_capability: _SessionEventBatchCapability,
    status_capability: _SubagentStatusCapability,
) -> None:
    """Drain one child's transcript in ordered, byte-capped batches."""
    retry_prefixes = (
        f"subagent_batch:{entry.child_conversation_id}:",
        f"subagent_item:{entry.child_conversation_id}:",
    )
    if any(item_retry_tracker.has_pending_retry_prefix(prefix) for prefix in retry_prefixes):
        # The failed head item still owns the source cursor. Avoid reparsing a
        # large child transcript on every poll while its capped backoff runs.
        return
    transcript_root = sandboxed_transcript_root(bridge_dir)
    if transcript_root is not None and not _SANDBOXED_PLAIN_ID_RE.fullmatch(entry.subagent_id):
        return
    jsonl_path = subagents_dir / f"agent-{entry.subagent_id}.jsonl"
    # A slow or hung filesystem must not stall the runner's event loop.
    size = await asyncio.to_thread(_contained_transcript_size, jsonl_path, transcript_root)
    if size is None:
        return
    if (
        size == entry.byte_offset
        and entry.last_status == ("failed" if entry.delivery_error else "idle")
        and entry.observed_model == entry.posted_model
    ):
        # Everything is forwarded and reported. Entries outlive their child, so
        # reading each one on every poll adds up over a long session.
        return
    result = await asyncio.to_thread(
        read_transcript_items_from_offset,
        jsonl_path,
        entry.byte_offset,
        start_line=0,
        agent_name=agent_name,
        current_response_id=None,
        include_sidechains=True,
        transcript_root=transcript_root,
    )
    seen_source_ids = list(entry.seen_source_ids)
    seen = set(seen_source_ids)
    pending, safe_offset = _pending_items_from_records(result, seen, entry.byte_offset)
    new_entry = entry
    if result.latest_model is not None:
        new_entry = replace(new_entry, observed_model=result.latest_model)
    if safe_offset != entry.byte_offset:
        new_entry = replace(new_entry, byte_offset=safe_offset)
        await checkpoint.put(new_entry)

    batches = await asyncio.to_thread(_partition_subagent_batches, pending)
    now = time.time()
    had_item = False
    for batch in batches:
        retry_key = f"subagent_batch:{entry.child_conversation_id}:{batch[0].item.source_id}"
        item_retry_keys = [
            f"subagent_item:{entry.child_conversation_id}:{pending.item.source_id}"
            for pending in batch
        ]
        retry_individually = any(
            item_retry_tracker.has_retry_state(item_key) for item_key in item_retry_keys
        )
        if item_retry_tracker.retry_delay_s(retry_key) is not None or any(
            item_retry_tracker.retry_delay_s(item_key) is not None for item_key in item_retry_keys
        ):
            break
        drop_reason = batch[0].drop_reason if len(batch) == 1 else None
        completed_items: list[_PendingSubagentItem] = []
        delivered = False
        stop_after_batch = False
        if drop_reason is not None:
            item = batch[0].item
            _logger.error(
                "Dropping oversized claude-native sub-agent transcript item; "
                "child=%s source_id=%s",
                entry.child_conversation_id,
                item.source_id,
                extra={
                    "session_id": entry.child_conversation_id,
                    "event_name": "claude_subagent_transcript_dropped",
                    "attributes": {
                        "parent_session_id": parent_session_id,
                        "drop_reason": "oversized_item",
                        "item_count": 1,
                        "http_status": 413,
                        "attempts": 0,
                        "response_id": item.response_id,
                    },
                },
            )
            append_dead_letter(
                bridge_dir,
                session_id=entry.child_conversation_id,
                event_type="external_conversation_item",
                payload={
                    "source_id": item.source_id,
                    "item_type": item.item_type,
                    "item_data": item.data,
                    "response_id": item.response_id,
                },
                reason=drop_reason,
                delivered_ambiguous=False,
                # Keep startup replay from retrying a payload that cannot fit.
                http_status=413,
            )
            completed_items.extend(batch)
            new_entry = replace(
                new_entry,
                last_activity_ts=now,
                delivery_error=_SUBAGENT_DROPPED_ITEM_REASON,
            )
        elif not retry_individually:
            try:
                await _post_external_conversation_items(
                    client,
                    session_id=entry.child_conversation_id,
                    items=batch,
                    batch_capability=batch_capability,
                )
            except httpx.HTTPError as exc:
                decision = item_retry_tracker.record_failure(
                    retry_key,
                    exc,
                    session_id=entry.child_conversation_id,
                    max_transient_attempts=_SUBAGENT_BATCH_MAX_TRANSIENT_ATTEMPTS,
                )
                # A rate-limited batch is retried whole: splitting it sends one post per item.
                rate_limited = (
                    isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
                )
                if not decision.exhausted or rate_limited:
                    _logger.warning(
                        "Failed to forward claude-native sub-agent item batch; "
                        "child=%s items=%s attempt=%s permanent=%s "
                        "next_retry_s=%.3f http_status=%s",
                        entry.child_conversation_id,
                        len(batch),
                        decision.attempts,
                        decision.permanent,
                        decision.delay_s,
                        _http_status_for_log(exc),
                        exc_info=True,
                        extra={"session_id": parent_session_id},
                    )
                    break
                _logger.warning(
                    "Re-driving claude-native sub-agent transcript batch individually "
                    "after HTTP failures; child=%s items=%s attempts=%s http_status=%s",
                    entry.child_conversation_id,
                    len(batch),
                    decision.attempts,
                    _http_status_for_log(exc),
                    extra={"session_id": parent_session_id},
                )
                retry_individually = True
            else:
                completed_items.extend(batch)
                delivered = True
                item_retry_tracker.clear(retry_key)
        if retry_individually and drop_reason is None:
            for pending_item, item_retry_key in zip(batch, item_retry_keys, strict=True):
                item = pending_item.item
                try:
                    await _post_external_conversation_item(
                        client,
                        session_id=entry.child_conversation_id,
                        item=item,
                    )
                except httpx.HTTPError as item_exc:
                    item_decision = item_retry_tracker.record_failure(
                        item_retry_key, item_exc, session_id=entry.child_conversation_id
                    )
                    if not item_decision.exhausted:
                        stop_after_batch = True
                        _logger.warning(
                            "Failed to re-drive claude-native sub-agent transcript "
                            "item; child=%s source_id=%s attempt=%s "
                            "next_retry_s=%.3f http_status=%s",
                            entry.child_conversation_id,
                            item.source_id,
                            item_decision.attempts,
                            item_decision.delay_s,
                            _http_status_for_log(item_exc),
                            exc_info=True,
                            extra={"session_id": parent_session_id},
                        )
                        break
                    if _is_permanent_http_error(item_exc):
                        dead_letter_reason = "permanent HTTP failure after retries"
                        drop_category = "permanent_http_failure"
                    elif _is_subagent_delivery_not_confirmed(item_exc):
                        dead_letter_reason = "delivery not confirmed after retries"
                        drop_category = "delivery_not_confirmed"
                    else:
                        dead_letter_reason = "transient HTTP failure after retries"
                        drop_category = "transient_retries_exhausted"
                    _logger.error(
                        "Dropping claude-native sub-agent transcript item after "
                        "individual delivery retries; child=%s source_id=%s http_status=%s",
                        entry.child_conversation_id,
                        item.source_id,
                        _http_status_for_log(item_exc),
                        extra={
                            "session_id": entry.child_conversation_id,
                            "event_name": "claude_subagent_transcript_dropped",
                            "attributes": {
                                "parent_session_id": parent_session_id,
                                "drop_reason": drop_category,
                                "item_count": 1,
                                "http_status": _http_status_for_log(item_exc),
                                "attempts": item_decision.attempts,
                                "exception_type": type(item_exc).__name__,
                                "response_id": item.response_id,
                            },
                        },
                    )
                    append_dead_letter(
                        bridge_dir,
                        session_id=entry.child_conversation_id,
                        event_type="external_conversation_item",
                        payload={
                            "source_id": item.source_id,
                            "item_type": item.item_type,
                            "item_data": item.data,
                            "response_id": item.response_id,
                        },
                        reason=dead_letter_reason,
                        delivered_ambiguous=post_may_have_been_delivered(item_exc),
                        http_status=_http_status_for_log(item_exc),
                    )
                    new_entry = replace(
                        new_entry,
                        last_activity_ts=now,
                        delivery_error=_SUBAGENT_DROPPED_ITEM_REASON,
                    )
                else:
                    item_retry_tracker.clear(item_retry_key)
                    delivered = True
                completed_items.append(pending_item)
        had_item = had_item or delivered
        for pending_item in completed_items:
            source_id = pending_item.item.source_id
            seen.add(source_id)
            seen_source_ids.append(source_id)
        mid_turn = new_entry.mid_turn
        for pending_item in completed_items:
            mid_turn = _leaves_turn_open(pending_item.item, open_before=mid_turn)
        completed_offsets = [
            pending_item.checkpoint_after
            for pending_item in completed_items
            if pending_item.checkpoint_after is not None
        ]
        new_entry = replace(
            new_entry,
            byte_offset=max(completed_offsets, default=new_entry.byte_offset),
            seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
            last_activity_ts=now if delivered else new_entry.last_activity_ts,
            mid_turn=mid_turn,
        )
        await checkpoint.put(new_entry)
        if stop_after_batch:
            break

    reported_entry = await _post_subagent_model_if_new(
        client,
        entry=new_entry,
        parent_session_id=parent_session_id,
        retry_tracker=status_retry_tracker,
    )
    if reported_entry is not new_entry:
        new_entry = reported_entry
        await checkpoint.put(new_entry)

    delivery_pending = any(item.item.source_id not in seen for item in pending)
    idle_threshold_s = (
        _SUBAGENT_MID_TURN_IDLE_THRESHOLD_S if new_entry.mid_turn else _SUBAGENT_IDLE_THRESHOLD_S
    )
    desired_status: str | None = None
    if had_item:
        desired_status = "running"
    elif (
        not delivery_pending
        and new_entry.last_activity_ts is not None
        and now - new_entry.last_activity_ts > idle_threshold_s
    ):
        # A transcript lull is an idle observation, not an authoritative
        # completion: the child may still be working on its reply.
        desired_status = "failed" if new_entry.delivery_error else "idle"
    if desired_status is None or desired_status == new_entry.last_status:
        return
    retry_key = f"subagent_status:{entry.child_conversation_id}"
    if status_retry_tracker.retry_delay_s(retry_key) is not None:
        return
    try:
        delivered = True
        if desired_status == "idle":
            delivered = await status_capability.post_idle(
                client, session_id=entry.child_conversation_id
            )
        else:
            await post_external_session_status(
                client,
                session_id=entry.child_conversation_id,
                status=desired_status,
                output=new_entry.delivery_error if desired_status == "failed" else None,
            )
    except httpx.HTTPError as exc:
        decision = status_retry_tracker.record_failure(
            retry_key, exc, session_id=entry.child_conversation_id, give_up_after_budget=False
        )
        _logger.warning(
            "Failed to forward claude-native sub-agent status; child=%s status=%s "
            "attempt=%s next_retry_s=%.3f http_status=%s",
            entry.child_conversation_id,
            desired_status,
            decision.attempts,
            decision.delay_s,
            _http_status_for_log(exc),
            exc_info=True,
            extra={"session_id": parent_session_id},
        )
        # The server already published this status; only the hand-off to the parent failed.
        if decision.exhausted and _is_subagent_delivery_not_confirmed(exc):
            await checkpoint.put(replace(new_entry, last_status=desired_status))
        return
    # An idle observation an old server skipped isn't a delivery, so it keeps the backoff.
    status_retry_tracker.clear(retry_key, delivered=delivered)
    await checkpoint.put(replace(new_entry, last_status=desired_status))


async def _post_subagent_model_if_new(
    client: httpx.AsyncClient,
    *,
    entry: SubagentEntry,
    parent_session_id: str,
    retry_tracker: _PostRetryTracker,
) -> SubagentEntry:
    """
    Report a sub-agent's own model to its child session, deduped per child.

    A Task spawn can run on a different model than the parent, and the child
    session has no other source for it: without this report its
    ``reported_model`` stays empty and surfaces fall back to the parent's.

    :param client: Omnigent HTTP client.
    :param entry: Child cursor carrying ``observed_model`` and ``posted_model``.
    :param parent_session_id: Parent session id, used for log context.
    :param retry_tracker: Backoff state for metadata posts to sub-agents.
    :returns: ``entry`` unchanged when there is nothing to post or the post
        should be retried, else a copy with ``posted_model`` advanced.
    """
    model = entry.observed_model
    if model is None or model == entry.posted_model:
        return entry
    retry_key = f"subagent_model:{entry.child_conversation_id}"
    if retry_tracker.retry_delay_s(retry_key) is not None:
        return entry
    try:
        await _post_external_model_change(
            client, session_id=entry.child_conversation_id, model=model
        )
    except httpx.HTTPError as exc:
        # A transient failure is retried until the report lands: giving up would mark the
        # model posted without delivering it.
        decision = retry_tracker.record_failure(
            retry_key, exc, session_id=entry.child_conversation_id, give_up_after_budget=False
        )
        _logger.warning(
            "Failed to report claude-native sub-agent model; child=%s model=%s "
            "attempt=%s permanent=%s http_status=%s",
            entry.child_conversation_id,
            model,
            decision.attempts,
            decision.permanent,
            _http_status_for_log(exc),
            exc_info=True,
            extra={"session_id": parent_session_id},
        )
        if not decision.exhausted:
            return entry
        # Stop retrying a rejected report; a later model change posts again.
    else:
        retry_tracker.clear(retry_key)
    return replace(entry, posted_model=model)


def _tool_use_ids_in_transcript(
    transcript_path: Path,
    *,
    include_sidechains: bool,
    transcript_root: Path | None = None,
) -> tuple[frozenset[str], _JsonlReadResult] | None:
    """Return assistant spawn tool-use ids from a Claude transcript's complete records.

    Resumes after this path's spawn-id memo entry for the same sidechain mode,
    which :func:`_spawn_tool_use_ids_cached` keeps only while the file has grown
    since that scan; a rewrite caught by the resume check is read from the start.
    A partial trailing record is left unread because Claude may still be writing
    it; the next watcher poll reads the completed record.

    :param transcript_path: Claude JSONL transcript to inspect.
    :param include_sidechains: Whether records mirrored from child agents
        belong to this transcript owner.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: Every spawn tool-use id in the transcript and the read's result,
        or ``None`` when the file could not be read so the caller retries on
        the next poll.
    """
    with _SPAWN_TOOL_USE_ID_CACHE_LOCK:
        previous = _SPAWN_TOOL_USE_ID_CACHE.get(transcript_path)
    if previous is not None and previous.include_sidechains != include_sidechains:
        previous = None
    try:
        read_result = _read_complete_jsonl_records(
            transcript_path,
            byte_offset=previous.byte_offset if previous is not None else 0,
            start_line=0,
            resume_check=previous.tail if previous is not None else b"",
            transcript_root=transcript_root,
        )
    except OSError:
        return None
    if read_result.os_error is not None:
        return None
    tool_use_ids: set[str] = set()
    for jsonl_record in read_result.records:
        if jsonl_record.text is None:
            continue
        try:
            record = json.loads(jsonl_record.text)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("isSidechain") is True and not include_sidechains:
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            # Only the sub-agent spawn tool mints the ids in ``.meta.json``.
            # Restricting to it keeps an unrelated tool-use id collision from
            # making a legitimate spawn look ambiguous.
            if block.get("name") not in _SUBAGENT_SPAWN_TOOL_NAMES:
                continue
            tool_use_id = block.get("id")
            if isinstance(tool_use_id, str) and tool_use_id:
                tool_use_ids.add(tool_use_id)
    if previous is not None and not read_result.restarted:
        return previous.tool_use_ids | tool_use_ids, read_result
    return frozenset(tool_use_ids), read_result


@dataclass(frozen=True)
class _TranscriptSpawnIdCacheEntry:
    """Spawn tool-use IDs cached for a transcript's size, mtime and sidechain mode.

    ``byte_offset`` follows the last complete record scanned, where a grown
    transcript's next scan resumes while ``tail`` still precedes it.
    """

    size: int
    mtime_ns: int
    include_sidechains: bool
    tool_use_ids: frozenset[str]
    byte_offset: int = 0
    tail: bytes = b""


# Spawn-id memo keyed by transcript path: an unregistered meta re-runs
# correlation every poll, so unchanged files must not be re-parsed. Shared by
# every session's forwarder thread (hence the lock); LRU entries age out.
_SPAWN_TOOL_USE_ID_CACHE: dict[Path, _TranscriptSpawnIdCacheEntry] = {}
_SPAWN_TOOL_USE_ID_CACHE_LOCK = threading.Lock()
_SPAWN_TOOL_USE_ID_CACHE_MAX_ENTRIES = 1024


def _spawn_tool_use_ids_cached(
    transcript_path: Path,
    *,
    include_sidechains: bool,
    transcript_root: Path | None = None,
) -> frozenset[str]:
    """
    :func:`_tool_use_ids_in_transcript`, rescanning only when the file changed.

    A file that grew with the bytes before the previous scan's end unchanged
    is scanned from there; any other change rescans it from the start.

    :param transcript_path: Claude JSONL transcript to inspect.
    :param include_sidechains: Forwarded to :func:`_tool_use_ids_in_transcript`.
    :param transcript_root: Forwarded to :func:`_tool_use_ids_in_transcript`.
    :returns: Spawn tool-use ids owned by this transcript; empty when it
        cannot be read.
    """
    if (
        transcript_root is not None
        and contained_transcript_path(transcript_path, transcript_root) is None
    ):
        return frozenset()
    try:
        stat = transcript_path.stat()
    except OSError:
        with _SPAWN_TOOL_USE_ID_CACHE_LOCK:
            _SPAWN_TOOL_USE_ID_CACHE.pop(transcript_path, None)
        return frozenset()
    with _SPAWN_TOOL_USE_ID_CACHE_LOCK:
        cached = _SPAWN_TOOL_USE_ID_CACHE.pop(transcript_path, None)
        if cached is not None and cached.include_sidechains == include_sidechains:
            if cached.size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
                # Re-insert so the entry is the most recently used.
                _SPAWN_TOOL_USE_ID_CACHE[transcript_path] = cached
                return cached.tool_use_ids
            if cached.size < stat.st_size:
                # Kept so the scan resumes after it.
                _SPAWN_TOOL_USE_ID_CACHE[transcript_path] = cached
    # Stat before read: a write landing in between is filed under the older
    # stat, so the next poll sees a changed file and scans it.
    scanned = _tool_use_ids_in_transcript(
        transcript_path,
        include_sidechains=include_sidechains,
        **({"transcript_root": transcript_root} if transcript_root is not None else {}),
    )
    if scanned is None:
        # A failed read is not an empty transcript; leave it uncached so the
        # next poll retries instead of trusting an empty result.
        return frozenset()
    tool_use_ids, read_result = scanned
    with _SPAWN_TOOL_USE_ID_CACHE_LOCK:
        _SPAWN_TOOL_USE_ID_CACHE.pop(transcript_path, None)
        _SPAWN_TOOL_USE_ID_CACHE[transcript_path] = _TranscriptSpawnIdCacheEntry(
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            include_sidechains=include_sidechains,
            tool_use_ids=tool_use_ids,
            byte_offset=read_result.byte_offset,
            tail=read_result.tail,
        )
        while len(_SPAWN_TOOL_USE_ID_CACHE) > _SPAWN_TOOL_USE_ID_CACHE_MAX_ENTRIES:
            _SPAWN_TOOL_USE_ID_CACHE.pop(next(iter(_SPAWN_TOOL_USE_ID_CACHE)))
    return tool_use_ids


@dataclass
class _UnresolvedSubagentMeta:
    """Failed resolve attempts for one unregistered sub-agent ``.meta.json``.

    ``set_aside_inputs`` holds the resolve inputs seen when the attempt budget
    ran out; the meta is retried only once they differ.
    """

    attempts: int = 0
    set_aside_inputs: tuple[object, ...] | None = None


# Resolve attempts keyed by meta path, kept per process like the spawn-id memo.
_UNRESOLVED_SUBAGENT_METAS: dict[Path, _UnresolvedSubagentMeta] = {}
_UNRESOLVED_SUBAGENT_METAS_LOCK = threading.Lock()
_UNRESOLVED_SUBAGENT_METAS_MAX_ENTRIES = 1024
_SUBAGENT_RESOLVE_ATTEMPTS = 8


def _file_change_key(
    path: Path, transcript_root: Path | None
) -> tuple[str, int, int] | tuple[str]:
    """Name, size and mtime of *path*, or just its name when it cannot be stat'd."""
    try:
        stat = stat_transcript(path, transcript_root)
    except OSError:
        return (path.name,)
    return (path.name, stat.st_size, stat.st_mtime_ns)


def _subagent_resolve_inputs(
    transcript_path: Path,
    subagents_dir: Path,
    meta_paths: list[Path],
    transcript_root: Path | None,
) -> dict[Path, tuple[object, ...]]:
    """Stat the files resolving each meta reads: the meta itself and every transcript."""
    transcripts = tuple(
        _file_change_key(path, transcript_root)
        for path in [transcript_path, *sorted(subagents_dir.glob("agent-*.jsonl"))]
    )
    return {
        meta_path: (_file_change_key(meta_path, transcript_root), transcripts)
        for meta_path in meta_paths
    }


def _subagent_meta_set_aside(meta_path: Path, inputs: tuple[object, ...]) -> bool:
    """Whether *meta_path* used up its resolve attempts and nothing it reads has changed."""
    with _UNRESOLVED_SUBAGENT_METAS_LOCK:
        entry = _UNRESOLVED_SUBAGENT_METAS.get(meta_path)
        return entry is not None and entry.set_aside_inputs == inputs


def _record_unresolved_subagent_meta(
    meta_path: Path,
    inputs: tuple[object, ...],
    *,
    parent_session_id: str,
    reason: str,
) -> None:
    """Count a failed resolve attempt, setting the meta aside with one WARNING at the budget."""
    with _UNRESOLVED_SUBAGENT_METAS_LOCK:
        entry = _UNRESOLVED_SUBAGENT_METAS.pop(meta_path, None) or _UnresolvedSubagentMeta()
        entry.attempts += 1
        if entry.attempts >= _SUBAGENT_RESOLVE_ATTEMPTS:
            entry.set_aside_inputs = inputs
        _UNRESOLVED_SUBAGENT_METAS[meta_path] = entry
        while len(_UNRESOLVED_SUBAGENT_METAS) > _UNRESOLVED_SUBAGENT_METAS_MAX_ENTRIES:
            _UNRESOLVED_SUBAGENT_METAS.pop(next(iter(_UNRESOLVED_SUBAGENT_METAS)))
    if entry.attempts == _SUBAGENT_RESOLVE_ATTEMPTS:
        subagent_id = _subagent_id_from_meta_path(meta_path)
        _logger.warning(
            "Setting aside claude-native sub-agent that did not resolve in %s polls; "
            "it is retried when its meta or a transcript changes; parent_session=%s "
            "subagent_id=%s reason=%s",
            entry.attempts,
            parent_session_id,
            subagent_id,
            reason,
            extra={
                "session_id": parent_session_id,
                "event_name": "claude_subagent_set_aside",
                "attributes": {"subagent_id": subagent_id, "reason": reason},
            },
        )


def _forget_unresolved_subagent_meta(meta_path: Path) -> None:
    """Drop the resolve attempts of a meta that resolved."""
    with _UNRESOLVED_SUBAGENT_METAS_LOCK:
        _UNRESOLVED_SUBAGENT_METAS.pop(meta_path, None)


def _subagent_own_spawn_tool_use_id(
    agent_jsonl_path: Path, transcript_root: Path | None = None
) -> str | None:
    """Return the spawn tool-use id that created the sub-agent owning
    *agent_jsonl_path*, read from its sibling ``agent-<id>.meta.json``.

    Used by :func:`_subagent_parents_by_tool_use` to drop a sub-agent's own
    spawn id from the ownership its transcript contributes. Returns ``None``
    when the meta is missing or malformed, which leaves correlation unchanged.
    """
    meta_path = agent_jsonl_path.with_name(
        agent_jsonl_path.name.removesuffix(".jsonl") + ".meta.json"
    )
    meta = _read_subagent_meta(meta_path, transcript_root)
    return meta.get("toolUseId") if meta is not None else None


def _subagent_parents_by_tool_use(
    transcript_path: Path,
    subagents_dir: Path,
    transcript_root: Path | None = None,
) -> dict[str, str | None]:
    """Correlate Claude spawn tool ids to their immediate transcript owner.

    Scans the root transcript and every ``agent-*.jsonl``, reading a file
    only when its size or mtime changed since the previous scan, and a grown
    file only from where that scan stopped. The caller only invokes this while
    an unregistered meta is due for a resolve attempt.
    """
    owners: dict[str, str | None] = {}
    ambiguous: set[str] = set()
    transcript_owners: list[tuple[Path, str | None]] = [(transcript_path, None)]
    transcript_owners.extend(
        (path, _subagent_id_from_meta_path(path))
        for path in sorted(subagents_dir.glob("agent-*.jsonl"))
        if transcript_root is None
        or _SANDBOXED_PLAIN_ID_RE.fullmatch(_subagent_id_from_meta_path(path))
    )
    for path, owner_id in transcript_owners:
        # A ``fork`` sub-agent starts from a copy of the parent conversation,
        # which includes the Agent/Task record that spawned the fork itself.
        # Counting that inherited copy would make the fork an owner of its own
        # spawn id — self-parenting it, or colliding with the real issuer so
        # the id is dropped as ambiguous below. Either way the fork never
        # resolves to a parent and is never registered as a child row. An agent
        # is never its own parent, so skip only its own spawn id; ids it
        # genuinely issued for its children still count.
        own_spawn_tool_use_id = (
            _subagent_own_spawn_tool_use_id(path, transcript_root)
            if owner_id is not None
            else None
        )
        for tool_use_id in _spawn_tool_use_ids_cached(
            path,
            include_sidechains=owner_id is not None,
            **({"transcript_root": transcript_root} if transcript_root is not None else {}),
        ):
            if tool_use_id == own_spawn_tool_use_id:
                continue
            if tool_use_id in owners and owners[tool_use_id] != owner_id:
                ambiguous.add(tool_use_id)
            else:
                owners[tool_use_id] = owner_id
    for tool_use_id in ambiguous:
        owners.pop(tool_use_id, None)
    return owners


async def _forward_available_subagents(
    *,
    client: httpx.AsyncClient,
    parent_session_id: str,
    bridge_dir: Path,
    transcript_path: Path,
    state: SubagentForwardState,
    agent_name: str,
    start_retry_tracker: _PostRetryTracker,
    item_retry_tracker: _PostRetryTracker,
    status_retry_tracker: _PostRetryTracker,
    batch_capability: _SessionEventBatchCapability | None = None,
    status_capability: _SubagentStatusCapability | None = None,
) -> SubagentForwardState:
    """
    Discover new Claude Task-tool sub-agents on disk, mint Omnigent child
    conversations for them, tail their transcripts, and publish
    activity observations.

    Idempotent across forwarder restarts: ``state`` (persisted to
    ``subagent_forwarder.json``) holds the Omnigent child id and byte
    offset for every sub-agent already seen. Sub-agents whose
    ``.meta.json`` appears for the first time are registered with AP
    via ``external_subagent_start``; sub-agents already in ``state``
    just have their ``.jsonl`` tailed forward.

    :param client: Omnigent HTTP client.
    :param parent_session_id: Parent (claude-native) conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param transcript_path: Parent's transcript JSONL — used to
        locate the sibling ``subagents/`` directory.
    :param state: Current sub-agent cursor map.
    :param agent_name: Agent/model name to stamp on mirrored items
        (mirrors the value used for the parent's transcript).
    :param start_retry_tracker: Backoff tracker for failed
        ``external_subagent_start`` POSTs (keyed by ``subagent_id``).
    :param item_retry_tracker: Backoff tracker for failed
        ``external_conversation_item`` POSTs (keyed by source id).
    :param status_retry_tracker: Backoff tracker for failed
        ``external_session_status`` POSTs (keyed by
        ``status:<child_id>``).
    :param batch_capability: Process-local cache of whether the server accepts
        event arrays. A new cache is created for direct callers that omit it.
    :param status_capability: Process-local cache of whether the server accepts
        idle observations. A new cache is created for direct callers that omit it.
    :returns: Updated state with new sub-agents registered and
        existing sub-agents' cursors advanced.
    """
    subagents_dir = _subagents_dir_for_transcript(transcript_path)
    transcript_root = sandboxed_transcript_root(bridge_dir)
    if transcript_root is not None and (
        subagents_dir.is_symlink()
        or contained_transcript_path(subagents_dir, transcript_root) is None
    ):
        return state
    if not subagents_dir.is_dir():
        return state
    if batch_capability is None:
        batch_capability = _SessionEventBatchCapability()
    if status_capability is None:
        status_capability = _SubagentStatusCapability()

    # ── Register newly-appeared sub-agents ──────────────
    # ``glob`` is sync; offload to a thread so we don't stat the
    # filesystem on the event loop.
    meta_paths = await asyncio.to_thread(lambda: sorted(subagents_dir.glob(_SUBAGENT_META_GLOB)))
    if transcript_root is not None:
        meta_paths = [
            path
            for path in meta_paths
            if _SANDBOXED_PLAIN_ID_RE.fullmatch(_subagent_id_from_meta_path(path))
        ]
    updated = state
    candidate_meta_paths = [
        path
        for path in meta_paths
        if (sid := _subagent_id_from_meta_path(path)) not in updated.subagents
        and start_retry_tracker.retry_delay_s(f"subagent_start:{sid}") is None
    ]
    # Stat before reading, so a write landing during this pass makes the next one retry.
    resolve_inputs = (
        await asyncio.to_thread(
            _subagent_resolve_inputs,
            transcript_path,
            subagents_dir,
            candidate_meta_paths,
            transcript_root,
        )
        if candidate_meta_paths
        else {}
    )
    registered_count = len(updated.subagents)
    candidate_meta_paths = [
        path
        for path in candidate_meta_paths
        if not _subagent_meta_set_aside(path, (*resolve_inputs[path], registered_count))
    ]

    def record_unresolved(meta_path: Path, reason: str) -> None:
        _record_unresolved_subagent_meta(
            meta_path,
            (*resolve_inputs[meta_path], registered_count),
            parent_session_id=parent_session_id,
            reason=reason,
        )

    parents_by_tool_use = (
        await asyncio.to_thread(
            _subagent_parents_by_tool_use,
            transcript_path,
            subagents_dir,
            *((transcript_root,) if transcript_root is not None else ()),
        )
        if candidate_meta_paths
        else {}
    )
    pending: list[tuple[Path, _SubagentMeta, str | None]] = []
    for meta_path in candidate_meta_paths:
        meta = await asyncio.to_thread(
            _read_subagent_meta, meta_path, *((transcript_root,) if transcript_root else ())
        )
        if meta is None:
            record_unresolved(meta_path, "unreadable_meta")
            continue
        tool_use_id = meta.get("toolUseId")
        if "parentAgentId" in meta:
            parent_subagent_id = meta["parentAgentId"]
        elif meta.get("spawnDepth") == 1:
            parent_subagent_id = None
        elif tool_use_id is not None and tool_use_id in parents_by_tool_use:
            parent_subagent_id = parents_by_tool_use[tool_use_id]
        else:
            # No transcript owns this spawn yet: the record is still mid-write, or
            # it resolved to two owners and was dropped as ambiguous. Either way we
            # retry next tick; log so a persistent miss (e.g. a transcript-format
            # drift) is diagnosable rather than silent.
            _logger.debug(
                "Deferring claude-native sub-agent with no resolved parent; "
                "parent_session=%s subagent_id=%s tool_use_id=%s",
                parent_session_id,
                _subagent_id_from_meta_path(meta_path),
                tool_use_id,
            )
            record_unresolved(meta_path, "spawn_not_found")
            continue
        pending.append((meta_path, meta, parent_subagent_id))

    while pending:
        deferred: list[tuple[Path, _SubagentMeta, str | None]] = []
        made_progress = False
        for meta_path, meta, parent_subagent_id in pending:
            subagent_id = _subagent_id_from_meta_path(meta_path)
            retry_key = f"subagent_start:{subagent_id}"
            if parent_subagent_id is None:
                immediate_parent_session_id = parent_session_id
            else:
                parent_entry = updated.subagents.get(parent_subagent_id)
                if parent_entry is None:
                    deferred.append((meta_path, meta, parent_subagent_id))
                    continue
                if not parent_entry.child_conversation_id:
                    # The parent was parked (registration exhausted its retries),
                    # so its conversation will never exist and this child can never
                    # attach. Park the child too rather than re-resolving it every
                    # tick; the empty child id filters it out of the tail loops.
                    if subagent_id not in updated.subagents:
                        # No dead letter: the child can't be replayed anywhere
                        # correct — its parent conversation never existed, and a
                        # replay would re-post it under the root session and
                        # flatten the hierarchy. The WARNING is the recovery signal.
                        _logger.warning(
                            "Parking claude-native sub-agent whose parent was "
                            "dropped; parent_session=%s subagent_id=%s "
                            "parent_subagent_id=%s",
                            parent_session_id,
                            subagent_id,
                            parent_subagent_id,
                        )
                        updated = SubagentForwardState(
                            subagents={
                                **updated.subagents,
                                subagent_id: SubagentEntry(
                                    subagent_id=subagent_id,
                                    child_conversation_id="",
                                    parent_subagent_id=parent_subagent_id,
                                    parked_by_run=parent_entry.parked_by_run,
                                ),
                            }
                        )
                        await _write_subagent_forward_state_async(bridge_dir, updated)
                        made_progress = True
                    continue
                immediate_parent_session_id = parent_entry.child_conversation_id
            if start_retry_tracker.retry_delay_s(retry_key) is not None:
                # Rate limited since this poll began: it registers on a later poll.
                continue
            try:
                child_id = await _post_external_subagent_start(
                    client,
                    parent_session_id=immediate_parent_session_id,
                    subagent_id=subagent_id,
                    agent_type=meta["agentType"],
                    description=meta["description"],
                    tool_use_id=meta.get("toolUseId"),
                )
            except httpx.HTTPError as exc:
                decision = start_retry_tracker.record_failure(
                    retry_key, exc, session_id=immediate_parent_session_id
                )
                if decision.exhausted:
                    _logger.error(
                        "Dropping claude-native sub-agent after %s; "
                        "parent_session=%s subagent_id=%s attempts=%s http_status=%s",
                        _exhausted_cause(decision),
                        immediate_parent_session_id,
                        subagent_id,
                        decision.attempts,
                        _http_status_for_log(exc),
                        extra={
                            "session_id": immediate_parent_session_id,
                            "event_name": "claude_subagent_start_dropped",
                            "attributes": {
                                "subagent_id": subagent_id,
                                "drop_reason": (
                                    "permanent_http_failure"
                                    if decision.permanent
                                    else "transient_retries_exhausted"
                                ),
                                "attempts": decision.attempts,
                                "http_status": _http_status_for_log(exc),
                            },
                        },
                    )
                    append_dead_letter(
                        bridge_dir,
                        session_id=immediate_parent_session_id,
                        event_type="external_subagent_start",
                        payload={
                            "subagent_id": subagent_id,
                            "agent_type": meta["agentType"],
                            "description": meta["description"],
                            **({"tool_use_id": meta["toolUseId"]} if "toolUseId" in meta else {}),
                            "parent_subagent_id": parent_subagent_id,
                        },
                        reason=(
                            "permanent HTTP failure after retries"
                            if decision.permanent
                            else "transient HTTP failure after retries"
                        ),
                        delivered_ambiguous=post_may_have_been_delivered(exc),
                        http_status=_http_status_for_log(exc),
                    )
                    updated = SubagentForwardState(
                        subagents={
                            **updated.subagents,
                            subagent_id: SubagentEntry(
                                subagent_id=subagent_id,
                                child_conversation_id="",
                                parent_subagent_id=parent_subagent_id,
                                # A start given up after its budget is tried again
                                # by the next run; a rejected one stays parked.
                                parked_by_run=(
                                    _FORWARDER_RUN_ID if decision.budget_exhausted else None
                                ),
                            ),
                        }
                    )
                    await _write_subagent_forward_state_async(bridge_dir, updated)
                    continue
                _logger.warning(
                    "Failed to register claude-native sub-agent; parent_session=%s "
                    "subagent_id=%s attempt=%s permanent=%s next_retry_s=%.3f "
                    "http_status=%s",
                    immediate_parent_session_id,
                    subagent_id,
                    decision.attempts,
                    decision.permanent,
                    decision.delay_s,
                    _http_status_for_log(exc),
                    exc_info=True,
                    extra={"session_id": immediate_parent_session_id},
                )
                continue
            start_retry_tracker.clear(retry_key)
            updated = SubagentForwardState(
                subagents={
                    **updated.subagents,
                    subagent_id: SubagentEntry(
                        subagent_id=subagent_id,
                        child_conversation_id=child_id,
                        parent_subagent_id=parent_subagent_id,
                    ),
                }
            )
            await _write_subagent_forward_state_async(bridge_dir, updated)
            made_progress = True
        if not made_progress:
            # A full pass registered nothing: every deferred child is waiting on a
            # parent we haven't seen on disk yet. Retry next tick; log the stuck
            # set so a parent that never arrives doesn't strand children silently.
            if deferred:
                _logger.debug(
                    "Deferring claude-native sub-agents whose parent is not yet "
                    "registered; parent_session=%s pending=%s",
                    parent_session_id,
                    [_subagent_id_from_meta_path(path) for path, _, _ in deferred],
                )
            for meta_path, _, parent_subagent_id in deferred:
                # A parent awaiting its own start retry is still progressing.
                if not start_retry_tracker.has_retry_state(f"subagent_start:{parent_subagent_id}"):
                    record_unresolved(meta_path, "parent_not_registered")
            break
        pending = deferred
    for meta_path in candidate_meta_paths:
        if _subagent_id_from_meta_path(meta_path) in updated.subagents:
            _forget_unresolved_subagent_meta(meta_path)

    checkpoint = _SubagentStateCheckpoint(bridge_dir, updated)
    semaphore = asyncio.Semaphore(_SUBAGENT_FORWARD_CONCURRENCY)

    async def _drain(entry: SubagentEntry) -> None:
        if not entry.child_conversation_id:
            return
        async with semaphore:
            await _forward_one_subagent(
                client=client,
                parent_session_id=parent_session_id,
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=entry,
                agent_name=agent_name,
                checkpoint=checkpoint,
                item_retry_tracker=item_retry_tracker,
                status_retry_tracker=status_retry_tracker,
                batch_capability=batch_capability,
                status_capability=status_capability,
            )

    entries = list(updated.subagents.values())
    results = await asyncio.gather(
        *(_drain(entry) for entry in entries),
        return_exceptions=True,
    )
    for entry, result in zip(entries, results, strict=True):
        if isinstance(result, Exception):
            _logger.error(
                "Claude sub-agent transcript worker failed; child=%s",
                entry.child_conversation_id,
                exc_info=result,
                extra={"session_id": parent_session_id},
            )
    return checkpoint.state


def _cumulative_cost_from_status_state(state: dict[str, object] | None) -> float | None:
    """
    Extract Claude Code's cumulative session cost from a statusLine snapshot.

    :param state: Parsed ``context.json`` payload from
        :func:`read_claude_context_state`, or ``None`` when none captured
        yet.
    :returns: ``state["total_cost_usd"]`` as a non-negative float, or
        ``None`` when absent / malformed. This is the authoritative
        whole-session total — it includes Task sub-agent spend once Claude
        Code settles it — but lags while a sub-agent is still running.
    """
    if not isinstance(state, dict):
        return None
    raw = state.get("total_cost_usd")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if raw < 0:
        return None
    return float(raw)


def _api_duration_from_status_state(state: dict[str, object] | None) -> float | None:
    """
    Extract the API time Claude has spent so far from a statusLine snapshot.

    :param state: Parsed ``context.json`` payload, or ``None``.
    :returns: ``state["total_api_duration_ms"]``, e.g. ``0.0`` before the
        process's first API call, or ``None`` when absent / malformed.
    """
    if not isinstance(state, dict):
        return None
    raw = state.get("total_api_duration_ms")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return None
    return float(raw)


def _resume_adjusted_status_cost(
    *,
    bridge_dir: Path,
    transcript_path: Path,
    status_cost: float | None,
    api_duration_ms: float | None,
    dedupe: _ForwardDedupeState,
    session_id: str,
) -> float | None:
    """
    Add back the cost a cold resume seeded when Claude didn't restore it.

    A cold resume seeds the session's recorded cost into Claude through a
    ``cost-state`` transcript record in Claude Code's own format. A release
    that stops reading it would restart the statusLine total at $0, and the
    server, which keeps only the highest total, would stall the session cost.

    Claude restores the seed exactly and only adds to it, so a total below
    the seed proves a fresh count. The decision is made before the resumed
    process's first API call, when its total is the seed or $0, so it
    doesn't depend on what that call costs. If the forwarder only sees a
    total after a call, one at or above the seed is taken as restored,
    which can't count the seed twice. The decision is persisted, so a
    restarted forwarder keeps it.

    Reads and writes the bridge dir; call via :func:`asyncio.to_thread`.

    :param bridge_dir: Native Claude bridge directory holding the baseline.
    :param transcript_path: Transcript being forwarded; its stem is the
        running Claude session id.
    :param status_cost: The statusLine total, or ``None`` when not captured.
    :param api_duration_ms: The statusLine's API time, ``0.0`` before the
        first API call, or ``None`` when not reported.
    :param dedupe: Caches the baseline and its decision; mutated in place.
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``, for logs.
    :returns: *status_cost*, plus the seeded cost when Claude counted from
        zero.
    """
    if not dedupe.resume_cost_baseline_read:
        dedupe.resume_cost_baseline_read = True
        try:
            dedupe.resume_cost_baseline = read_resume_cost_baseline(bridge_dir)
        except (OSError, ValueError):
            _logger.warning(
                "Could not read the cost seeded on cold resume; session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
    baseline = dedupe.resume_cost_baseline
    if (
        baseline is None
        or status_cost is None
        or transcript_path.stem != baseline.claude_session_id
    ):
        return status_cost
    if baseline.restored is None:
        if status_cost <= 0 and api_duration_ms != 0:
            # No total from before the first API call, and none billed yet.
            return status_cost
        restored = status_cost >= baseline.cost_usd
        baseline = replace(baseline, restored=restored)
        dedupe.resume_cost_baseline = baseline
        try:
            write_resume_cost_baseline(bridge_dir, baseline)
        except (OSError, RuntimeError):
            _logger.warning(
                "Could not persist the cold-resume cost decision; session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        if not restored:
            _logger.warning(
                "Claude Code did not restore the cost seeded on cold resume; adding "
                "$%.4f to its total; session=%s claude_session=%s",
                baseline.cost_usd,
                session_id,
                baseline.claude_session_id,
                extra={"session_id": session_id},
            )
    if baseline.restored:
        return status_cost
    return baseline.cost_usd + status_cost


def _transcript_cost_size_cached(
    transcript_path: Path,
    *,
    include_sidechains: bool,
    cache: dict[Path, _TranscriptCostCacheEntry],
    transcript_root: Path | None = None,
) -> float | None:
    """
    Cumulative transcript cost, recomputed only when the file grows.

    Wraps :func:`tally_transcript_cost` with a per-process size-keyed
    cache so an unchanged transcript isn't re-parsed every poll, and a
    grown one prices only its appended records unless it was rewritten.
    On a forwarder restart the cache starts empty and the first call
    prices the full file, so the estimate is correct across restarts.

    :param transcript_path: Transcript JSONL path.
    :param include_sidechains: Forwarded to
        :func:`tally_transcript_cost` — ``False`` for a
        parent transcript (sub-agent records are sidechains counted
        elsewhere), ``True`` for a sub-agent's own transcript.
    :param cache: Per-session cache mapping transcript path to its last
        computed :class:`_TranscriptCostCacheEntry`. Mutated in place.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: Cumulative USD cost, or ``None`` when nothing is priceable
        (missing file included).
    """
    if (
        transcript_root is not None
        and contained_transcript_path(transcript_path, transcript_root) is None
    ):
        return None
    try:
        size = stat_transcript(transcript_path, transcript_root).st_size
    except OSError:
        return None
    cached = cache.get(transcript_path)
    if cached is not None and cached.size == size:
        return cached.cost_usd
    tally = tally_transcript_cost(
        transcript_path,
        include_sidechains=include_sidechains,
        tally=cached.tally if cached is not None and size > cached.size else None,
        **({"transcript_root": transcript_root} if transcript_root is not None else {}),
    )
    cost = tally.cost_usd
    cache[transcript_path] = _TranscriptCostCacheEntry(size=size, cost_usd=cost, tally=tally)
    return cost


def _subagent_cost_estimates(
    parent_transcript_path: Path,
    active_subagents: list[SubagentEntry],
    cost_cache: dict[Path, _TranscriptCostCacheEntry],
    transcript_root: Path | None = None,
) -> dict[str, float]:
    """
    Price each tracked sub-agent's own transcript, keyed by child conversation.

    Synchronous transcript I/O; call via :func:`asyncio.to_thread`.

    :param parent_transcript_path: Parent transcript JSONL path; its sibling
        ``subagents/`` directory holds ``agent-<id>.jsonl`` files.
    :param active_subagents: Sub-agents with a minted child conversation.
    :param cost_cache: Size-keyed transcript cost cache, mutated in place.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: ``{child_conversation_id: usd}`` for priceable transcripts, e.g.
        ``{"conv_child": 0.55}``.
    """
    subagents_dir = _subagents_dir_for_transcript(parent_transcript_path)
    costs: dict[str, float] = {}
    for entry in active_subagents:
        if transcript_root is not None and not _SANDBOXED_PLAIN_ID_RE.fullmatch(entry.subagent_id):
            continue
        cost = _transcript_cost_size_cached(
            subagents_dir / f"agent-{entry.subagent_id}.jsonl",
            include_sidechains=True,
            cache=cost_cache,
            transcript_root=transcript_root,
        )
        if cost is not None and entry.child_conversation_id:
            costs[entry.child_conversation_id] = cost
    return costs


def _session_cost_estimate(
    *,
    parent_transcript_path: Path,
    subagent_costs: Mapping[str, float],
    status_cost: float | None,
    cost_cache: dict[Path, _TranscriptCostCacheEntry],
    transcript_root: Path | None = None,
) -> float | None:
    """
    Compute ``max(S, C)`` for the parent session's POLICY/budget cost.

    This is the value the cost-budget gate reads (``policy_cost_usd``),
    NOT the displayed cost — display uses ``S`` alone so the badge matches
    the Claude TUI ``/cost``. Synchronous (does transcript file I/O) —
    call via :func:`asyncio.to_thread`. ``C`` is the forwarder's real-time
    estimate: the parent transcript's own cost (sidechains excluded) plus
    the sum of each tracked sub-agent's own transcript cost (each priced
    once per API response — see
    :func:`compute_transcript_cumulative_cost`). ``S`` is the statusLine
    total. See :func:`_forward_session_cost` for why the two are combined
    with ``max`` rather than added.

    :param parent_transcript_path: Parent transcript JSONL path; its
        sibling ``subagents/`` directory holds the sub-agent transcripts.
    :param subagent_costs: Each tracked sub-agent's own transcript cost, from
        :func:`_subagent_cost_estimates`.
    :param status_cost: ``S`` — the statusLine total, or ``None`` when
        not captured yet.
    :param cost_cache: Per-session size-keyed transcript cost cache,
        mutated in place.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: ``max(S, C)`` in USD, or ``None`` when neither source
        yields a priceable cost.
    """
    estimate: float | None = _transcript_cost_size_cached(
        parent_transcript_path,
        include_sidechains=False,
        cache=cost_cache,
        transcript_root=transcript_root,
    )
    if subagent_costs:
        # Seed the accumulator from the parent cost, or 0.0 when the parent
        # had nothing priceable — so sub-agent cost still contributes to C.
        estimate = (estimate or 0.0) + sum(subagent_costs.values())
    candidates = [cost for cost in (status_cost, estimate) if cost is not None]
    if not candidates:
        return None
    return max(candidates)


async def _forward_session_cost(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    parent_transcript_path: Path,
    subagent_state: SubagentForwardState,
    dedupe: _ForwardDedupeState,
    cost_cache: dict[Path, _TranscriptCostCacheEntry],
) -> None:
    """
    POST the parent session's cost as TWO values: display and policy.

    The parent session's cost-budget policy gates EVERY tool call in the
    Claude process — including a Task sub-agent's, whose ``PreToolUse``
    hook the runner evaluates against this parent session (the bridge has
    one active session id; there is no per-sub-agent policy routing). But
    Claude Code's statusLine ``total_cost_usd`` (``S``) is **frozen for
    the entire duration of a sub-agent run** — the statusLine isn't even
    invoked while a sub-agent runs; ``S`` jumps to the sub-agent-inclusive
    total only when the sub-agent returns (verified live). So a value
    based on ``S`` alone can't gate a runaway sub-agent mid-turn.

    Display and enforcement therefore need different numbers, posted as
    two separate fields the server persists independently:

    - ``cumulative_cost_usd`` = ``S`` verbatim — the DISPLAY cost. The
      parent badge then matches ``/cost`` in the Claude TUI exactly (``S``
      is Claude's own billing and already includes sub-agent spend once
      settled). It is frozen during a sub-agent run; that's acceptable
      for display.
    - ``policy_cost_usd`` = ``max(S, C)`` — the POLICY/budget cost. ``C``
      is the forwarder's real-time estimate (parent transcript own
      messages + each tracked sub-agent's transcript, each response
      priced once). ``C`` advances while ``S`` is frozen, so the
      gate sees in-flight sub-agent spend and can block mid-turn. With no
      sub-agent there is no lag, so it equals ``S``.

    The brief intra-turn divergence (badge shows frozen ``S`` while the
    gate uses the higher live ``C``) is intentional and reconciles at the
    turn boundary when ``S`` jumps; ``max`` keeps both monotonic.

    After a cold resume that Claude counted from $0, ``S`` includes the
    seeded cost (see :func:`_resume_adjusted_status_cost`).

    Best-effort, like the other forwarder posts: a failed POST is retried
    on the next poll (the ``dedupe`` baselines advance only on success).

    :param client: Omnigent HTTP client.
    :param session_id: Parent (claude-native) conversation id the cost is
        attributed to, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Claude bridge directory (holds the
        statusLine snapshot read for ``S``).
    :param parent_transcript_path: Parent transcript JSONL path — used for
        the ``C`` estimate and to locate the ``subagents/`` directory.
    :param subagent_state: Current sub-agent cursor map; its tracked
        sub-agents' transcripts contribute to ``C``.
    :param dedupe: Carries ``posted_cost`` (display ``S``) and
        ``posted_policy_cost`` (``max(S, C)``) so steady values aren't
        re-POSTed each poll; mutated in place on a successful post.
    :param cost_cache: Per-session size-keyed transcript cost cache,
        mutated in place.
    :returns: None.
    """
    if time.monotonic() < dedupe.cost_retry_not_before:
        return

    def read_status_cost() -> tuple[dict[str, object] | None, float | None]:
        state = read_claude_context_state(bridge_dir)
        cost = _resume_adjusted_status_cost(
            bridge_dir=bridge_dir,
            transcript_path=parent_transcript_path,
            status_cost=_cumulative_cost_from_status_state(state),
            api_duration_ms=_api_duration_from_status_state(state),
            dedupe=dedupe,
            session_id=session_id,
        )
        return state, cost

    status_state, status_cost = await asyncio.to_thread(read_status_cost)
    active_subagents = [
        entry for entry in subagent_state.subagents.values() if entry.child_conversation_id
    ]
    # Display cost: the statusLine total S verbatim (matches /cost).
    display_cost = status_cost
    # Policy/budget cost: with no sub-agent it equals S; with a sub-agent
    # running it is max(S, real-time transcript estimate) so the gate sees
    # in-flight spend while S is frozen.
    subagent_costs: dict[str, float] = {}
    if not active_subagents:
        policy_cost = status_cost
    else:

        def estimate() -> tuple[dict[str, float], float | None]:
            # One pricing pass feeds both the policy estimate and the display estimates.
            transcript_root = sandboxed_transcript_root(bridge_dir)
            costs = _subagent_cost_estimates(
                parent_transcript_path, active_subagents, cost_cache, transcript_root
            )
            return costs, _session_cost_estimate(
                parent_transcript_path=parent_transcript_path,
                subagent_costs=costs,
                status_cost=status_cost,
                cost_cache=cost_cache,
                transcript_root=transcript_root,
            )

        subagent_costs, policy_cost = await asyncio.to_thread(estimate)
    # Build the payload from whichever values are present AND have advanced.
    # Monotonic per field: never walk a total backwards — guards a transient
    # lower transcript read (e.g. just after a rotation) and suppresses
    # steady-state churn. The two fields advance independently (policy_cost
    # moves mid-turn while display_cost/S is frozen).
    payload: dict[str, object] = {}
    if display_cost is not None and (
        dedupe.posted_cost is None or display_cost > dedupe.posted_cost
    ):
        payload["cumulative_cost_usd"] = display_cost
    if policy_cost is not None and (
        dedupe.posted_policy_cost is None or policy_cost > dedupe.posted_policy_cost
    ):
        payload["policy_cost_usd"] = policy_cost
    if not payload:
        return
    # Tag a display-cost (S) advance with the active model captured by the
    # statusLine wrapper (``{"model": "claude-opus-4-8", ...}`` in context.json).
    # claude-native sends no token counts with its cost, so the server has
    # nothing to attribute the cost to per-model without this — leaving it out
    # of the TOKEN USAGE breakdown while the session total still counts it. Sent
    # only when the display cost moves: that is the value being attributed
    # (``policy_cost_usd``-only mid-turn posts carry no new display cost).
    if "cumulative_cost_usd" in payload and isinstance(status_state, dict):
        model = status_state.get("model")
        if isinstance(model, str) and model:
            payload["model"] = model
    # Display-only estimates ride a cost post (never alone) so an older server ignores
    # them; one that moves while neither cost advances waits for the next post.
    if subagent_costs and subagent_costs != dedupe.posted_subagent_costs:
        payload["subagent_costs_usd"] = subagent_costs
    try:
        await _post_external_session_usage(
            client,
            session_id=session_id,
            usage=payload,
        )
    except httpx.HTTPError as exc:
        _note_forwarding_interrupted()
        dedupe.cost_retry_failures += 1
        delay = min(30.0, float(2 ** min(dedupe.cost_retry_failures - 1, 5)))
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            raw_retry_after = exc.response.headers.get("retry-after")
            with contextlib.suppress(ValueError):
                delay = max(delay, float(raw_retry_after)) if raw_retry_after else delay
        dedupe.cost_retry_not_before = time.monotonic() + delay
        _logger.warning(
            "Failed to forward Claude session cost; session=%s http_status=%s retry_in=%.1fs",
            session_id,
            _http_status_for_log(exc),
            delay,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    _note_confirmed_delivery()
    dedupe.cost_retry_failures = 0
    dedupe.cost_retry_not_before = 0.0
    if "cumulative_cost_usd" in payload:
        dedupe.posted_cost = display_cost
    if "policy_cost_usd" in payload:
        dedupe.posted_policy_cost = policy_cost
    if "subagent_costs_usd" in payload:
        dedupe.posted_subagent_costs = subagent_costs


async def _drain_pause(seconds: float) -> None:
    """Pause between a draining backlog's item posts; a helper so tests can stub it."""
    await asyncio.sleep(seconds)


async def _supervisor_sleep(seconds: float) -> None:
    """
    Sleep helper used between forwarder restarts.

    Exists as a private indirection so tests can stub the wait
    without monkeypatching the global ``asyncio.sleep`` (which would
    leak across the whole pytest process; see project test rule 14).

    :param seconds: Duration to sleep, e.g. ``1.0``.
    """
    await asyncio.sleep(seconds)


def _supervisor_monotonic() -> float:
    """
    Monotonic clock reading used to measure forwarder uptime.

    Exists as a private indirection so tests can drive the
    healthy-uptime branch deterministically without touching the
    global ``time.monotonic`` (same module-singleton hazard as
    ``asyncio.sleep``).

    :returns: Seconds from an unspecified monotonic epoch.
    """
    return time.monotonic()


async def supervise_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    start_at_end: bool,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
    skip_user_messages: bool = False,
    start_at_offset: int | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
) -> None:
    """
    Run :func:`forward_claude_transcript_to_session` under a restart supervisor.

    The forwarder's own loop catches :class:`Exception` per iteration,
    but an error raised outside that catch (e.g. during the
    ``async with httpx.AsyncClient`` setup) or an unexpected normal
    return would otherwise kill the task silently and leave the chat
    view permanently desynced from the running terminal. This
    supervisor restarts the forwarder with bounded exponential
    backoff so a transient crash recovers without operator action.

    Cancellation is honored: :class:`asyncio.CancelledError` exits
    the loop cleanly so the parent's teardown sequence (terminal
    stop, bridge cleanup) runs as before. Other
    :class:`BaseException` subclasses (``KeyboardInterrupt``,
    ``SystemExit``, ``GeneratorExit``) also propagate — only
    :class:`Exception` subclasses trigger a restart, so process-
    shutdown signals are not swallowed.

    The on-disk cursor in ``bridge_dir`` is the durable source of
    truth for progress, so restarts resume exactly where the prior
    run left off — ``start_at_end`` is only consulted on a cold
    bridge with no persisted cursor.

    :param base_url: Omnigent server base URL, e.g.
        ``"http://localhost:6767"``.
    :param headers: Static HTTP headers for Omnigent requests. Authorization
        is normally supplied via ``auth`` instead so OAuth tokens are
        refreshed per request.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param bridge_dir: Native Claude bridge directory.
    :param agent_name: Agent/model name to stamp on mirrored output.
    :param start_at_end: When ``True`` and no prior forward cursor
        exists, start from the current transcript end.
    :param start_at_offset: Byte length of a resume prefix this launch
        synthesized. Forwarded verbatim; see
        :func:`forward_claude_transcript_to_session`.
    :param poll_interval_s: Seconds between transcript polls inside
        the forwarder loop. Forwarded verbatim.
    :param auth: Optional httpx Auth that mints a fresh bearer token
        per request, e.g. ``_server_auth(profile)``. Forwarded verbatim
        to :func:`forward_claude_transcript_to_session`.
    :returns: Never normally returns; cancel the task to stop it.
    """
    backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
    while True:
        run_started_at = _supervisor_monotonic()
        crash_exc: Exception | None = None
        try:
            await forward_claude_transcript_to_session(
                base_url=base_url,
                headers=headers,
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name=agent_name,
                start_at_end=start_at_end,
                poll_interval_s=poll_interval_s,
                auth=auth,
                skip_user_messages=skip_user_messages,
                start_at_offset=start_at_offset,
                event_dispatcher=event_dispatcher,
            )
            # The forwarder loop is ``while True`` and is not expected
            # to return normally. Treat any normal return as a crash
            # and restart.
            _logger.warning(
                "Claude transcript forwarder returned unexpectedly; restarting; session=%s",
                session_id,
                extra={"session_id": session_id},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — supervisor restarts on any Exception
            crash_exc = exc
        run_duration_s = _supervisor_monotonic() - run_started_at
        if run_duration_s >= _SUPERVISOR_HEALTHY_UPTIME_S:
            backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
        if crash_exc is not None:
            # Log AFTER the healthy-uptime reset so the reported delay
            # matches the sleep that actually follows.
            _logger.error(
                "Claude transcript forwarder crashed; restarting in %.1fs; session=%s",
                backoff_s,
                session_id,
                exc_info=crash_exc,
                extra={"session_id": session_id},
            )
        await _supervisor_sleep(backoff_s)
        backoff_s = min(backoff_s * 2.0, _SUPERVISOR_MAX_BACKOFF_S)


async def _maybe_rotate_session_on_clear(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    state: HookForwardState,
) -> str | None:
    """
    Rotate the active Omnigent session when Claude reports ``/clear``.

    :param client: Omnigent HTTP client.
    :param session_id: Currently active Omnigent session id, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :param state: Current hook cursor state.
    :returns: New active session id when rotation succeeded, otherwise
        ``None`` (no clear pending, or the rotation failed and was consumed
        to avoid a re-rotation loop).
    """
    result = await asyncio.to_thread(_read_hook_events_for_state, bridge_dir, state)
    clear_record = next(
        (
            record
            for record in result.records
            if record.event_name == "SessionStart" and record.source == "clear"
        ),
        None,
    )
    if clear_record is None:
        return None

    # Consume this clear hook EXACTLY ONCE. If the rotation raises partway
    # (e.g. the terminal transfer returns 400 because the target already owns a
    # terminal), we must still advance the cursor: otherwise the forwarder's
    # next poll re-reads the same clear record and re-rotates — creating a fresh
    # replacement session every poll, unbounded. A single /clear rotates at most
    # once; a failed rotation is logged and skipped (the old session simply
    # keeps running) rather than retried forever.
    durable = HookForwardState(
        event_cursor=clear_record.event_cursor,
        byte_offset=clear_record.byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(
            bridge_dir / _HOOKS_FILE,
            clear_record.byte_offset,
        ),
    )
    new_session_id: str | None = None
    try:
        if clear_record.clear_rotated_to:
            new_session_id = clear_record.clear_rotated_to
        else:
            new_session_id = await _create_clear_replacement_session(
                client=client,
                old_session_id=session_id,
                bridge_dir=bridge_dir,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.exception(
            "Claude /clear rotation failed; consuming the clear hook to avoid a "
            "re-rotation loop. old_session=%s",
            session_id,
            extra={"session_id": session_id},
        )
    await _write_hook_state_async(bridge_dir, durable)
    reset_transcript_forward_state(bridge_dir, reset_hooks=False)
    if clear_record.transcript_path is not None:
        # A cleared native conversation has no copied history to skip.
        await _ensure_state_for_transcript(
            bridge_dir=bridge_dir,
            state=None,
            transcript_path=clear_record.transcript_path,
            start_at_end=False,
            session_id=new_session_id or session_id,
        )
    return new_session_id


async def _seed_fork_transcript_forward_state(
    *,
    bridge_dir: Path,
    transcript_path: Path | None,
) -> None:
    """
    Seed transcript forwarding after Omnigent has forked history.

    Claude fork transcripts start with copied source-session records.
    The Omnigent fork endpoint has already copied those conversation items,
    so forwarding must begin at the current end of the new Claude
    transcript rather than replaying the copied prefix.

    :param bridge_dir: Native Claude bridge directory.
    :param transcript_path: New Claude fork transcript path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``. ``None``
        falls back to removing the stale cursor.
    :returns: None.
    """
    if transcript_path is None:
        reset_transcript_forward_state(bridge_dir, reset_hooks=False)
        return
    reset_transcript_forward_state(bridge_dir, reset_hooks=False)
    transcript_root = sandboxed_transcript_root(bridge_dir)
    byte_offset = await asyncio.to_thread(_transcript_end_offset, transcript_path, transcript_root)
    state = TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(
            transcript_path, byte_offset, transcript_root=transcript_root
        ),
    )
    await _write_forward_state_async(bridge_dir, state)


async def _create_clear_replacement_session(
    *,
    client: httpx.AsyncClient,
    old_session_id: str,
    bridge_dir: Path,
) -> str:
    """
    Create the fresh Omnigent session for a Claude ``/clear`` event.

    :param client: Omnigent HTTP client.
    :param old_session_id: Session being rotated away from, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :returns: New Omnigent session id, e.g. ``"conv_new"``.
    :raises httpx.HTTPError: If Omnigent rejects session creation, new-session
        binding, or terminal transfer. Clearing the old runner binding is
        best-effort after the bridge has rotated.
    :raises RuntimeError: If the old session snapshot is malformed.
    """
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
    labels.setdefault(BRIDGE_ID_LABEL_KEY, read_bridge_id(bridge_dir) or old_session_id)

    create_body = clear_replacement_create_body(old, agent_id=agent_id, labels=labels)
    create_resp = await client.post("/v1/sessions", json=create_body)
    if (unfiled_body := unfiled_clear_replacement_body(create_body, create_resp)) is not None:
        create_resp = await client.post("/v1/sessions", json=unfiled_body)
    create_resp.raise_for_status()
    created = _parse_json_response(create_resp, context="clear-replacement session create")
    new_session_id = created.get("id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise RuntimeError("clear replacement session response did not include id")

    if isinstance(runner_id, str) and runner_id:
        bind_resp = await client.patch(
            f"/v1/sessions/{url_component(new_session_id)}",
            json={"runner_id": runner_id},
        )
        bind_resp.raise_for_status()

    terminal_id = terminal_resource_id("claude", "main")
    transfer_resp = await client.post(
        (
            f"/v1/sessions/{url_component(old_session_id)}"
            f"/resources/terminals/{url_component(terminal_id)}/transfer"
        ),
        json={"target_session_id": new_session_id},
    )
    transfer_resp.raise_for_status()

    write_active_session_id(bridge_dir, new_session_id)
    clear_resp = await client.patch(
        f"/v1/sessions/{url_component(old_session_id)}",
        json={
            "runner_id": "",
            # Re-key the superseded session onto a DISTINCT "-cleared" bridge id.
            # The new session keeps the original bridge id (set above) and owns
            # the live terminal/pane in D(original); the old session must NOT
            # share that dir, or resuming it (host wake-on-message /
            # ``omnigent claude --resume``) would put a second forwarder on the
            # live transcript (duplicate items) and trip the executor's
            # "no longer active after /clear" guard. ``_auto_create_claude_terminal``
            # recognises this exact marker and cold-resumes the old session in
            # its own isolated D("{id}-cleared"); the executor spawn_env resolves
            # the same label, so both agree.
            "labels": {BRIDGE_ID_LABEL_KEY: f"{old_session_id}-cleared"},
        },
    )
    if clear_resp.status_code >= 400:
        _logger.warning(
            "Failed to clear old claude-native runner binding after /clear; "
            "old_session=%s new_session=%s status=%s body=%s",
            old_session_id,
            new_session_id,
            clear_resp.status_code,
            clear_resp.text,
            extra={"session_id": old_session_id},
        )
    return new_session_id


async def _maybe_rotate_session_on_fork(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    state: HookForwardState,
) -> str | None:
    """
    Fork the active Omnigent session when Claude reports ``/fork``/``/branch``.

    The hook annotates branch-created ``SessionStart source=resume``
    records before recording them. The forwarder consumes that
    annotation so it does not have to infer branch state after
    ``state.json`` already points at the new Claude session id.

    :param client: Omnigent HTTP client.
    :param session_id: Currently active Omnigent session id, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :param state: Current hook cursor state.
    :returns: New active session id when fork rotation succeeded, otherwise
        ``None`` (no fork pending, or the rotation failed and was consumed to
        avoid a re-rotation loop).
    """
    result = await asyncio.to_thread(_read_hook_events_for_state, bridge_dir, state)
    transcript_root = sandboxed_transcript_root(bridge_dir)
    fork_record = next(
        (record for record in result.records if _is_fork_hook_record(record, transcript_root)),
        None,
    )
    if fork_record is None:
        return None

    # Consume this fork hook EXACTLY ONCE — see the matching guard in
    # _maybe_rotate_session_on_clear. A rotation that raises partway (e.g. a
    # terminal-transfer 400) must still advance the cursor so the next poll does
    # not re-read the same fork record and create another replacement session
    # without bound.
    durable = HookForwardState(
        event_cursor=fork_record.event_cursor,
        byte_offset=fork_record.byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(
            bridge_dir / _HOOKS_FILE,
            fork_record.byte_offset,
        ),
    )
    new_session_id: str | None = None
    try:
        if fork_record.fork_rotated_to:
            new_session_id = fork_record.fork_rotated_to
        else:
            new_session_id = await _create_fork_replacement_session(
                client=client,
                old_session_id=session_id,
                bridge_dir=bridge_dir,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.exception(
            "Claude /fork rotation failed; consuming the fork hook to avoid a "
            "re-rotation loop. old_session=%s",
            session_id,
            extra={"session_id": session_id},
        )
    await _write_hook_state_async(bridge_dir, durable)
    await _seed_fork_transcript_forward_state(
        bridge_dir=bridge_dir,
        transcript_path=fork_record.transcript_path,
    )
    return new_session_id


async def _create_fork_replacement_session(
    *,
    client: httpx.AsyncClient,
    old_session_id: str,
    bridge_dir: Path,
    up_to_response_id: str | None = None,
    empty: bool = False,
    hand_over: bool = True,
) -> str:
    """
    Create the forked Omnigent session for a Claude ``/fork``/``/branch``/``/rewind``.

    :param client: Omnigent HTTP client.
    :param old_session_id: Session being forked away from, e.g.
        ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :param up_to_response_id: Last response the fork keeps, e.g.
        ``"resp_claude_ab12"``, for a ``/rewind``; the fork then also keeps the
        source's title and sharing. ``None`` forks the whole history as before.
    :param empty: A ``/rewind`` to before the first prompt: the fork keeps no history,
        but is the same source-preserving continuation, shared as the source is.
    :param hand_over: Whether to point the bridge at the fork and release the old session
        once the terminal moved. A rewind passes ``False`` and does both as retryable
        steps of its own, so nothing after the transfer can lose a fork that owns the terminal.
    :returns: New Omnigent session id, e.g. ``"conv_fork"``.
    :raises httpx.HTTPError: If Omnigent rejects session fetch, fork,
        new-session binding, or terminal transfer. Clearing the old
        runner binding is best-effort after the bridge has rotated.
    :raises RuntimeError: If the Omnigent fork response is malformed.
    :raises _AmbiguousTerminalTransfer: If the terminal transfer may have happened; the
        fork is kept, for the poll loop to reconcile.
    """
    old = await _fetch_session_snapshot(client, old_session_id)
    runner_id = old.get("runner_id")

    rewind = up_to_response_id is not None or empty
    bridge_id = read_bridge_id(bridge_dir) or old_session_id
    fork_body: dict[str, object] = {}
    if rewind:
        if up_to_response_id is not None:
            fork_body["up_to_response_id"] = up_to_response_id
        else:
            fork_body["empty"] = True
        # A rewind carries the conversation on, so it is shared as the source is.
        fork_body["continuation"] = True
        title = old.get("title")
        if isinstance(title, str) and title:
            fork_body["title"] = title[:USER_SESSION_TITLE_MAX_CHARS]
    # Only a 429 is sent again: it was refused before it was acted on, so a fork is not doubled.
    fork_resp = await wait_out_rate_limits(
        lambda: client.post(
            f"/v1/sessions/{url_component(old_session_id)}/fork",
            json=fork_body,
        )
    )
    fork_resp.raise_for_status()
    forked = _parse_json_response(fork_resp, context=f"fork of session {old_session_id!r}")
    new_session_id = forked.get("id")
    if not isinstance(new_session_id, str) or not new_session_id:
        raise RuntimeError("fork replacement session response did not include id")

    try:
        # The fork may carry no bridge id of its own. Without the live terminal's,
        # binding the runner would launch a second Claude beside it and the
        # transfer below would be refused.
        label_resp = await wait_out_rate_limits(
            lambda: client.patch(
                f"/v1/sessions/{url_component(new_session_id)}",
                json={"labels": {BRIDGE_ID_LABEL_KEY: bridge_id}},
            )
        )
        label_resp.raise_for_status()

        if isinstance(runner_id, str) and runner_id:
            bind_resp = await wait_out_rate_limits(
                lambda: client.patch(
                    f"/v1/sessions/{url_component(new_session_id)}",
                    json={"runner_id": runner_id},
                )
            )
            bind_resp.raise_for_status()
    except BaseException:
        # Nothing has moved to the fork yet, so removing it loses nothing.
        await _discard_unplaced_fork(client, new_session_id)
        raise

    terminal_id = terminal_resource_id("claude", "main")
    try:
        # A 429 was refused before it was acted on, so it is safe to send again.
        transfer_resp = await wait_out_rate_limits(
            lambda: client.post(
                (
                    f"/v1/sessions/{url_component(old_session_id)}"
                    f"/resources/terminals/{url_component(terminal_id)}/transfer"
                ),
                json={"target_session_id": new_session_id},
            )
        )
        transfer_resp.raise_for_status()
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        # Only a refusal is definitive. A timeout, dropped response or server error
        # may follow a transfer that happened, and deleting the fork would then
        # close the live terminal it now owns.
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
            await _discard_unplaced_fork(client, new_session_id)
            if rewind and exc.response.status_code == 404:
                # The source no longer has the terminal: an earlier transfer, whose result
                # was lost, probably gave it to another fork. Do not carry on as if it had not.
                raise _TerminalAlreadyMoved(old_session_id) from exc
            raise
        if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
            # Never delivered, so nothing moved and the fork can go.
            await _discard_unplaced_fork(client, new_session_id)
            raise
        if rewind:
            raise _AmbiguousTerminalTransfer(new_session_id) from exc
        raise

    if hand_over:
        write_active_session_id(bridge_dir, new_session_id)
        await _release_old_session(
            client, old_session_id=old_session_id, new_session_id=new_session_id, rekey_old=rewind
        )
    return new_session_id


class _TerminalAlreadyMoved(Exception):
    """The source session no longer has the terminal a rewind meant to move."""

    def __init__(self, old_session_id: str) -> None:
        super().__init__(f"{old_session_id} no longer owns the terminal")


class _AmbiguousTerminalTransfer(Exception):
    """A rewind's terminal transfer got no definitive answer; the fork is kept to reconcile."""

    def __init__(self, new_session_id: str) -> None:
        super().__init__(f"terminal transfer to {new_session_id} has an unknown result")
        self.new_session_id = new_session_id


async def _release_old_session(
    client: httpx.AsyncClient,
    *,
    old_session_id: str,
    new_session_id: str,
    rekey_old: bool,
) -> bool:
    """
    Release the old session from the live terminal once a fork owns it.

    :param client: Omnigent HTTP client.
    :param old_session_id: The session the terminal came from, e.g. ``"conv_old"``.
    :param new_session_id: The fork that owns it, e.g. ``"conv_fork"``.
    :param rekey_old: Whether the old session gets its own bridge id, as a rewind's does.
    :returns: ``False`` only when the attempt may succeed later (a dropped connection or
        server error); a refusal is logged and not retried.
    """
    # Re-key the old session as /clear does, so resuming it never shares the
    # live terminal's bridge directory.
    try:
        clear_resp = await wait_out_rate_limits(
            lambda: client.patch(
                f"/v1/sessions/{url_component(old_session_id)}",
                json={
                    "runner_id": "",
                    **(
                        {"labels": {BRIDGE_ID_LABEL_KEY: f"{old_session_id}-cleared"}}
                        if rekey_old
                        else {}
                    ),
                },
            )
        )
    except httpx.TransportError:
        _logger.warning(
            "Could not release the old claude-native session; old_session=%s new_session=%s",
            old_session_id,
            new_session_id,
            exc_info=True,
            extra={"session_id": old_session_id},
        )
        return False
    if clear_resp.status_code >= 400:
        _logger.warning(
            "Failed to clear old claude-native runner binding after /fork; "
            "old_session=%s new_session=%s status=%s body=%s",
            old_session_id,
            new_session_id,
            clear_resp.status_code,
            clear_resp.text,
            extra={"session_id": old_session_id},
        )
        # A rate limit that outlasted the wait is unfinished too, not a refusal.
        return clear_resp.status_code < 500 and clear_resp.status_code != 429
    return True


async def _discard_unplaced_fork(client: httpx.AsyncClient, session_id: str) -> None:
    """
    Delete a fork whose terminal never moved to it, so it is not left in the sidebar.

    Best effort and not retried: the rotation has already failed and is only
    being reported.

    :param client: Omnigent HTTP client.
    :param session_id: The fork to remove, e.g. ``"conv_fork"``.
    """
    try:
        resp = await wait_out_rate_limits(
            lambda: client.delete(f"/v1/sessions/{url_component(session_id)}")
        )
        resp.raise_for_status()
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.warning(
            "Failed to remove the unplaced fork %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


@dataclass
class _RewindRetry:
    """A rewind a rate limit stopped before the fork moved anything, and its tries so far."""

    plan: _RewindPlan
    tries: int = 0


@dataclass
class _PendingRelease:
    """The old session of a finished rewind that is still bound to the runner."""

    old_session_id: str
    new_session_id: str
    attempts: int = 0


@dataclass(frozen=True)
class _RewindPlan:
    """
    A rewind to act on this poll.

    :param transcript_path: The transcript the rewind was found in.
    :param point: Where the conversation was cut.
    :param resume_offset: Where the new session's transcript cursor starts: the
        prompt that continues the rewind when it is already written, otherwise
        the snapshot end. Records before it still belong to the old session.
    """

    transcript_path: Path
    point: RewindPoint
    resume_offset: int


async def _plan_session_rewind(
    *,
    state: TranscriptForwardState,
    dedupe: _ForwardDedupeState,
    agent_name: str,
    snapshot_end: int,
    transcript_root: Path | None = None,
) -> _RewindPlan | None:
    """
    Decide from one transcript snapshot whether Claude's own ``/rewind`` rewound it.

    Claude rewinds in memory, so neither hooks nor the transcript say so until
    the next prompt: one that continues from an older record is the exact
    signal. It reads only up to *snapshot_end*, which the caller also forwards up to.

    :param state: Current transcript cursor.
    :param dedupe: Per-session state holding the last rewind acted on.
    :param agent_name: Agent/model name the transcript parser stamps on items.
    :param snapshot_end: Byte offset after the last complete record this poll uses.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: The plan, or ``None`` when nothing rewound.
    """
    if state.byte_offset is None:
        return None
    path = state.transcript_path
    mark = dedupe.rewind_mark
    if mark is None and state.rewound_resume_offset is not None:
        mark = RewindMark(state.rewound_parent_uuid, state.rewound_resume_offset)
    branched = await asyncio.to_thread(
        find_branched_prompt,
        path,
        cursor=state.byte_offset,
        end=snapshot_end,
        agent_name=agent_name,
        mark=mark,
        transcript_root=transcript_root,
    )
    if branched is None:
        return None
    return _RewindPlan(path, branched.point, branched.offset)


async def _rewind_cutoff_response_id(
    client: httpx.AsyncClient, *, session_id: str, point: RewindPoint
) -> tuple[bool, str | None]:
    """
    Name the last response the rewound session keeps, as the server stored it.

    The transcript can only say which response a record would be posted under;
    after a cold resume the earlier items were rebuilt under other ids. The
    server's own items are the ground truth, so the cut is the item just before
    the first prompt that was rewound away.

    :param client: Omnigent HTTP client.
    :param session_id: The session being rewound, e.g. ``"conv_old"``.
    :param point: Where the transcript says the conversation was cut.
    :returns: ``(found, response_id)``. ``found`` is whether the server placed
        the cut; ``response_id`` is ``None`` when nothing is kept. When the
        server cannot place it, the transcript's own answer comes back unplaced.
    """
    abandoned = point.abandoned
    if abandoned is None:
        return False, point.kept_response_id
    base = f"/v1/sessions/{url_component(session_id)}/items"
    try:
        for source_id in abandoned.source_ids:
            # Newest first, ``after`` names the items older than the rewound-away prompt.
            found, response_id = await _response_before_item(
                client, base, external_item_id(session_id, source_id)
            )
            if found:
                return True, response_id
        previous: str | None = None
        after: str | None = None
        text_matches: list[str | None] = []
        for _ in range(_REWIND_ITEM_PAGES):
            params: dict[str, str | int] = {"order": "asc", "limit": 1000}
            if after is not None:
                params["after"] = after
            resp = await client.get(base, params=params)
            if resp.status_code != 200:
                break
            page = resp.json()
            for item in page.get("data", []):
                if _rebuilt_record_uuid(session_id, abandoned, item) == abandoned.uuid:
                    return True, previous
                if abandoned.text and _is_user_message_with_text(item, abandoned.text):
                    text_matches.append(previous)
                response_id = item.get("response_id")
                if isinstance(response_id, str) and response_id.startswith("resp_"):
                    previous = response_id
            if not page.get("has_more") or not page.get("last_id"):
                # A continuation's copied items have new ids, so a prompt that is the
                # only one with this text is still placed; an ambiguous one is not.
                if len(text_matches) == 1:
                    return True, text_matches[0]
                break
            after = page["last_id"]
    except (httpx.HTTPError, ValueError):
        _logger.warning(
            "Could not read session items to place a /rewind; using the transcript's cut",
            exc_info=True,
            extra={"session_id": session_id},
        )
    return False, point.kept_response_id


async def _response_before_item(
    client: httpx.AsyncClient, base: str, item_id: str
) -> tuple[bool, str | None]:
    """
    Find the response of the nearest item before *item_id*, reading as far back as needed.

    Journal and sub-agent markers have no response of their own, so a page of them says
    nothing; it keeps reading older pages within a budget. Only a history that ends
    without one is empty, and a budget that runs out is not.

    :param client: Omnigent HTTP client.
    :param base: The session's items path.
    :param item_id: The item the prompt was posted as.
    :returns: ``(found, response_id)``: whether *item_id* exists, and the response before
        it, ``None`` only when nothing precedes it.
    :raises _RewindCutUnknown: When the budget ends before a response or the start.
    """
    after = item_id
    for _ in range(_REWIND_ITEM_PAGES):
        resp = await client.get(base, params={"after": after, "order": "desc", "limit": 100})
        if resp.status_code != 200:
            return False, None
        page = resp.json()
        if (response_id := _last_response_id(page.get("data"))) is not None:
            return True, response_id
        if not page.get("has_more") or not page.get("last_id"):
            return True, None
        after = page["last_id"]
    raise _RewindCutUnknown(item_id)


class _RewindCutUnknown(Exception):
    """Too many items follow the retained reply to say where a rewind cut, so nothing is forked."""


def _is_user_message_with_text(item: dict[str, object], text: str) -> bool:
    """Whether *item* is a user message whose text is exactly *text*."""
    if item.get("type") != "message" or item.get("role") != "user":
        return False
    content = item.get("content")
    parts = content if isinstance(content, list) else []
    joined = "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )
    return joined == text


def _last_response_id(items: object) -> str | None:
    """Return the response id of the nearest item (newest first) that has a real one."""
    for item in items if isinstance(items, list) else []:
        response_id = item.get("response_id") if isinstance(item, dict) else None
        if isinstance(response_id, str) and response_id.startswith("resp_"):
            return response_id
    return None


def _rebuilt_record_uuid(
    session_id: str, abandoned: AbandonedPrompt, item: dict[str, object]
) -> str:
    """Return the uuid a cold resume gave the transcript record it rebuilt *item* as."""
    from omnigent.harnesses.claude_native.main import _synthetic_claude_transcript_uuid

    return _synthetic_claude_transcript_uuid(
        session_id=session_id,
        external_session_id=abandoned.claude_session_id or "",
        item=item,
        index=0,
    )


async def _server_forks_continuations(client: httpx.AsyncClient) -> bool:
    """
    Ask the server, once per rewind, whether it takes a continuation fork.

    :param client: Omnigent HTTP client.
    :returns: ``True`` only when ``GET /v1/info`` says so; a server that predates it,
        has the feature off, or cannot be read leaves the rewind unhandled.
    """
    try:
        resp = await wait_out_rate_limits(lambda: client.get("/v1/info"))
        resp.raise_for_status()
        enabled = resp.json().get("session_fork_continuation") is True
    except (httpx.HTTPError, ValueError):
        _logger.warning("Could not read /v1/info before a /rewind", exc_info=True)
        return False
    if not enabled:
        _logger.info("This server does not take continuation forks; leaving a /rewind as it is")
    return enabled


async def _rotate_session_for_rewind(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    plan: _RewindPlan,
    dedupe: _ForwardDedupeState,
    agent_name: str,
) -> str | None:
    """
    Move the terminal to a fork cut at *plan*, leaving the old session its history.

    :param client: Omnigent HTTP client.
    :param session_id: Currently active Omnigent session id, e.g. ``"conv_old"``.
    :param bridge_dir: Native Claude bridge directory.
    :param plan: The rewind to carry out.
    :param dedupe: Per-session state; records that this rewind was acted on.
    :param agent_name: Agent/model name for the old session's notice.
    :returns: New active session id when the rotation succeeded, otherwise
        ``None`` (the rotation failed and was consumed to avoid a loop).
    """
    point = plan.point
    # Consume this rewind EXACTLY ONCE, as _maybe_rotate_session_on_fork does:
    # a failed rotation must not be found again by the next poll.
    dedupe.rewind_mark = RewindMark(point.parent_uuid, plan.resume_offset)
    if not await _server_forks_continuations(client):
        # Off, or an older server: the rewind is left as it always was, with the chat
        # on the old session.
        dedupe.rewind_retry = None
        return None
    new_session_id: str | None = None
    try:
        _, cutoff = await _rewind_cutoff_response_id(client, session_id=session_id, point=point)
        # A rewind to before the first prompt is the same continuation with nothing kept,
        # not a new session, so it is shared as the source is.
        new_session_id = await _create_fork_replacement_session(
            client=client,
            old_session_id=session_id,
            bridge_dir=bridge_dir,
            up_to_response_id=cutoff,
            empty=cutoff is None,
            hand_over=False,
        )
    except asyncio.CancelledError:
        raise
    except httpx.HTTPStatusError as exc:
        retry = dedupe.rewind_retry or _RewindRetry(plan)
        if exc.response.status_code == 429 and retry.tries < _REWIND_RETRY_POLLS:
            # Refused before anything moved: keep the plan, and the poll waits and asks again.
            retry.tries += 1
            dedupe.rewind_retry = retry
            _logger.warning(
                "Claude /rewind was rate limited before it moved; trying again next poll. "
                "old_session=%s",
                session_id,
                extra={"session_id": session_id},
            )
            return None
        dedupe.rewind_retry = None
        _logger.exception(
            "Claude /rewind rotation failed; consuming the rewind to avoid a "
            "re-rotation loop. old_session=%s",
            session_id,
            extra={"session_id": session_id},
        )
    except _AmbiguousTerminalTransfer as exc:
        # The terminal may have moved to the fork. Nothing here can tell which session owns
        # it, so the fork is kept and the session stops forwarding rather than posting the
        # continuation to the wrong one. A restart forwards again.
        dedupe.rewind_halted = (
            f"the terminal transfer to {exc.new_session_id} has an unknown result"
        )
        _logger.error(
            "Claude /rewind halted forwarding: %s. Fork %s was kept and may own the "
            "terminal; check it, or rewind again. old_session=%s",
            dedupe.rewind_halted,
            exc.new_session_id,
            session_id,
            extra={"session_id": session_id},
        )
    except _TerminalAlreadyMoved:
        dedupe.rewind_halted = f"{session_id} no longer owns the terminal"
        _logger.error(
            "Claude /rewind halted forwarding: %s, so an earlier transfer probably moved it "
            "to another fork. Check the newest fork of this session. old_session=%s",
            dedupe.rewind_halted,
            session_id,
            extra={"session_id": session_id},
        )
    except Exception:
        _logger.exception(
            "Claude /rewind rotation failed; consuming the rewind to avoid a "
            "re-rotation loop. old_session=%s",
            session_id,
            extra={"session_id": session_id},
        )
    if new_session_id is None:
        return None
    dedupe.rewind_retry = None
    # The fork owns the terminal, so nothing from here is undone.
    if await _finalize_rewind(
        client,
        bridge_dir=bridge_dir,
        old_session_id=session_id,
        new_session_id=new_session_id,
        plan=plan,
        dedupe=dedupe,
        agent_name=agent_name,
    ):
        return new_session_id
    return None


async def _finalize_rewind(
    client: httpx.AsyncClient,
    *,
    bridge_dir: Path,
    old_session_id: str,
    new_session_id: str,
    plan: _RewindPlan,
    dedupe: _ForwardDedupeState,
    agent_name: str,
) -> bool:
    """
    Finish a rewind whose fork owns the terminal: bridge, cursor, notice, release.

    :param client: Omnigent HTTP client.
    :param bridge_dir: Native Claude bridge directory.
    :param old_session_id: The session the rewind started from, e.g. ``"conv_old"``.
    :param new_session_id: The fork, e.g. ``"conv_fork"``.
    :param plan: The rewind carried out.
    :param dedupe: Per-session state; takes the release to retry, or the halt.
    :param agent_name: Agent/model name for the old session's notice.
    :returns: ``True`` when the bridge and the cursor name the fork. On ``False`` the
        session is halted, since the terminal moved but the bridge may not say so.
    """
    try:
        write_active_session_id(bridge_dir, new_session_id)
        await _write_forward_state_async(
            bridge_dir,
            TranscriptForwardState(
                transcript_path=plan.transcript_path,
                line_cursor=0,
                byte_offset=plan.resume_offset,
                cursor_fingerprint=_jsonl_cursor_fingerprint(
                    plan.transcript_path, plan.resume_offset
                ),
                rewound_parent_uuid=plan.point.parent_uuid,
                rewound_resume_offset=plan.resume_offset,
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        dedupe.rewind_halted = (
            f"the terminal moved to {new_session_id} but the bridge was not updated"
        )
        _logger.exception(
            "Claude /rewind halted forwarding: %s. old_session=%s",
            dedupe.rewind_halted,
            old_session_id,
            extra={"session_id": old_session_id},
        )
        return False
    # Best effort by design: it logs and swallows its own failures.
    await _post_clear_supersession(
        client,
        old_session_id=old_session_id,
        new_session_id=new_session_id,
        agent_name=agent_name,
        outcome=REWIND_OUTCOME,
        link_text=REWIND_LINK_TEXT,
        reason="rewind",
    )
    if not await _release_old_session(
        client, old_session_id=old_session_id, new_session_id=new_session_id, rekey_old=True
    ):
        dedupe.old_session_release = _PendingRelease(old_session_id, new_session_id)
    return True


async def _retry_old_session_release(
    client: httpx.AsyncClient, dedupe: _ForwardDedupeState
) -> None:
    """Retry releasing the old session of a finished rewind, a bounded number of polls."""
    release = dedupe.old_session_release
    if release is None:
        return
    release.attempts += 1
    done = await _release_old_session(
        client,
        old_session_id=release.old_session_id,
        new_session_id=release.new_session_id,
        rekey_old=True,
    )
    if done or release.attempts >= _REWIND_RETRY_POLLS:
        dedupe.old_session_release = None


def _stop_failure_detail(
    record: ClaudeHookRecord,
    *,
    session_id: str,
    transcript_context: FailureContext | None = None,
) -> str | None:
    """
    Return the reason a ``StopFailure`` hook gives for its failed turn.

    When ``error_details`` is absent, prefer an explicit API error from the
    same response; only the category-or-nothing fallback is logged as a
    WARNING so the missing field stays observable in structured logs.

    :param record: ``StopFailure`` hook record.
    :param session_id: Session id for structured warning logs on fallback.
    :param transcript_context: Explicit API-error evidence matched to this hook.
    :returns: The error detail, a category-only fallback, or ``None``.
    """
    if record.failure_message is not None:
        return record.failure_message
    if transcript_context is not None:
        message = transcript_context.get("native_error_message")
        if isinstance(message, str):
            return _display_text(message, is_api_error=True)
    _logger.warning(
        "StopFailure hook carried no error_details; using fallback detail; "
        "session=%s event_cursor=%s category=%s",
        session_id,
        record.event_cursor,
        record.failure_category,
        extra={"session_id": session_id},
    )
    if record.failure_category is not None:
        return f"Claude Code ended the turn with an API error ({record.failure_category})."
    return None


def _transcript_api_error_for_hook(
    bridge_dir: Path,
    record: ClaudeHookRecord,
    response_id: str | None,
    ended_response_ids: Collection[str | None] = (),
) -> tuple[FailureContext | None, str, str | None]:
    """Match retained API-error evidence, explaining why it cannot be reused."""
    if not record.claude_session_id:
        return None, "native_session_unavailable", None
    state = _read_forward_state(bridge_dir)
    if state is None:
        return None, "forward_state_unavailable", None
    # ``None`` on both sides is between turns: evidence kept then is the ended turn's.
    if state.current_response_id != response_id:
        return None, "response_mismatch", None
    context = state.api_error_context
    if not context:
        return None, "no_api_error_context", None
    if context.get("native_api_error_message") is not True:
        return None, "unmarked_error_context", None
    if context.get("native_session_id") != record.claude_session_id:
        return None, "native_session_mismatch", None
    if context.get("native_agent_role") == "subagent" or context.get("native_agent_id"):
        return None, "subagent_context", None
    if not isinstance(context.get("native_error_message"), str):
        return None, "error_text_unavailable", None
    owner = state.api_error_response_id
    if owner is not None and (
        owner in ended_response_ids
        or owner in (state.pending_settled_response_id, state.settled_response_id)
    ):
        return None, "response_already_settled", None
    if owner is not None and response_id is not None and owner != response_id:
        return None, "response_mismatch", None
    return context, "matched", owner


def _is_subagent_hook_record(
    record: ClaudeHookRecord,
    *,
    parent_claude_session_ids: Collection[str] | None = None,
) -> bool:
    """
    Return whether a hook record originated from a Claude subagent.

    Primary: a session id absent from the set of ids ever pinned to
    this bridge belongs to a background subagent process. In-process
    subagents share the parent's session id and transcript path, so an
    ``agent_id`` marks them. Fallback: the ``subagents/`` path component.
    """
    return _subagent_hook_reason(record, parent_claude_session_ids) is not None


def _superseded_failure_cursors(
    records: Sequence[ClaudeHookRecord], parent_claude_session_ids: Collection[str]
) -> set[int]:
    """Find failures followed by a submitted and completed parent turn in one batch."""
    completed_sessions: set[str] = set()
    submitted_sessions: set[str] = set()
    superseded: set[int] = set()
    for record in reversed(records):
        native_session_id = record.claude_session_id
        if not native_session_id or native_session_id not in parent_claude_session_ids:
            continue
        if _is_subagent_hook_record(record, parent_claude_session_ids=parent_claude_session_ids):
            continue
        if record.event_name == "SessionStart" and (
            record.source in {"clear", "startup"} or record.fork_detected or record.fork_rotated_to
        ):
            completed_sessions.discard(native_session_id)
            submitted_sessions.discard(native_session_id)
        elif record.event_name == "Stop":
            completed_sessions.add(native_session_id)
        elif record.event_name == "UserPromptSubmit" and native_session_id in completed_sessions:
            submitted_sessions.add(native_session_id)
        elif record.event_name == "StopFailure" and native_session_id in submitted_sessions:
            superseded.add(record.event_cursor)
    return superseded


def _subagent_hook_reason(
    record: ClaudeHookRecord, parent_claude_session_ids: Collection[str] | None
) -> str | None:
    """Explain the existing subagent suppression decision without changing it."""
    if record.agent_id is not None:
        return "native_agent_id"
    # Primary: id not in any id the parent has ever held → subagent.
    if (
        parent_claude_session_ids
        and record.claude_session_id
        and record.claude_session_id not in parent_claude_session_ids
    ):
        return "foreign_native_session_id"
    # Fallback: subagent directory structure.
    if record.transcript_path is None:
        return None
    return "subagent_transcript_path" if "subagents" in record.transcript_path.parts else None


def _stop_failure_context(
    record: ClaudeHookRecord,
    *,
    session_id: str,
    parent_claude_session_ids: Collection[str],
    diagnostic_health: Callable[[], FailureContext] | None = None,
    transcript_context: FailureContext | None = None,
    transcript_context_state: str | None = None,
) -> FailureContext:
    """Preserve hook evidence separately from the displayed error detail."""
    reason = _subagent_hook_reason(record, parent_claude_session_ids)
    # Transcript evidence only stands in for absent ``error_details``, matching
    # the precedence ``_stop_failure_detail`` applies to the displayed detail.
    explicit_api_error = transcript_context if record.failure_message is None else None
    context: dict[str, object] = {
        **(record.failure_context or {}),
        **(explicit_api_error or {}),
        "failure_id": native_failure_id(
            "claude_hook",
            session_id,
            record.claude_session_id,
            record.agent_id,
            record.event_cursor,
            record.byte_offset,
            record.recorded_at,
        ),
        "failure_source": "claude_hook",
        "native_harness": "claude-native",
        "native_error_category": record.failure_category,
        "transcript_error_context_state": transcript_context_state,
        "native_session_id": record.claude_session_id,
        "native_agent_id": record.agent_id,
        "native_agent_role": "subagent"
        if reason
        else (
            "session_agent" if record.claude_session_id in parent_claude_session_ids else "unknown"
        ),
        "failure_decision": "suppressed" if reason else "session_failed",
        "suppression_reason": reason,
        "detail_source": (
            "hook_error_details"
            if record.failure_message is not None
            else "explicit_api_error"
            if explicit_api_error is not None
            else "hook_error_category"
            if record.failure_category is not None
            else "missing"
        ),
        "native_hook_event": record.event_name,
        "native_hook_cursor": record.event_cursor,
        "native_hook_offset": record.byte_offset,
        "native_hook_recorded_at": record.recorded_at,
        "runner_version": VERSION,
    }
    if reason and len(parent_claude_session_ids) == 1:
        context["native_parent_session_id"] = next(iter(parent_claude_session_ids))
    if diagnostic_health is not None:
        try:
            context.update(diagnostic_health())
        except Exception as exc:  # noqa: BLE001 - diagnostics cannot interrupt forwarding
            _logger.debug("Claude diagnostic health snapshot failed: %s", type(exc).__name__)
    return normalize_failure_context(context)


def _log_transcript_failure(session_id: str, item: ClaudeTranscriptItem) -> None:
    """Observe transcript failures without manufacturing a failed status edge."""
    try:
        if (
            item.item_type == "error"
            and item.data.get("code") == AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE
        ):
            _logger.info(
                "Claude UserPromptSubmit hook blocked an agent delivery",
                extra=debug_event(
                    "claude_hook_blocked_agent_message",
                    session_id=session_id,
                    response_id=item.response_id,
                    item_code=AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE,
                ),
            )
        if item.failure_context is None:
            return
        context = {
            **item.failure_context,
            "failure_id": native_failure_id("claude_transcript", session_id, item.source_id),
            "failure_source": "claude_transcript",
            "detail_source": "explicit_api_error",
            "failure_decision": "observed",
            "runner_version": VERSION,
        }
        _logger.info(
            "Claude native API-error evidence observed; session=%s",
            session_id,
            extra=debug_event(
                "native_failure_observed",
                session_id=session_id,
                response_id=item.response_id,
                **failure_log_attributes(context),
            ),
        )
    except Exception as exc:  # noqa: BLE001 - telemetry cannot interrupt forwarding
        _logger.debug("Claude transcript failure telemetry failed: %s", type(exc).__name__)


def _is_fork_hook_record(record: ClaudeHookRecord, transcript_root: Path | None = None) -> bool:
    """
    Return whether a hook record represents Claude ``/fork``.

    The stable signal comes from Claude's structured ``forkedFrom``
    transcript metadata or a recent local-command record, not from the
    human-facing session title. Hook-side annotations are still
    honored for idempotency when the synchronous hook has already
    completed the Omnigent fork.

    :param record: Claude hook record read from hooks.jsonl.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: ``True`` when the active Omnigent session should be forked.
    """
    if record.fork_detected or record.fork_rotated_to:
        return True
    if record.event_name != "SessionStart" or record.source != "resume":
        return False
    if record.transcript_path is None or record.claude_session_id is None:
        return False
    if record.recorded_at is None:
        return False
    if record.previous_claude_session_id is None:
        return False
    if record.claude_session_was_seen is not False:
        return False
    return transcript_has_forked_from_marker(
        record.transcript_path,
        claude_session_id=record.claude_session_id,
        source_claude_session_id=record.previous_claude_session_id,
        transcript_root=transcript_root,
    ) or transcript_has_recent_local_command(
        record.transcript_path,
        claude_session_id=record.claude_session_id,
        recorded_at=record.recorded_at,
        command_names=_FORK_COMMAND_NAMES,
        transcript_root=transcript_root,
    )


async def _fetch_session_snapshot(
    client: httpx.AsyncClient,
    session_id: str,
) -> dict[str, object]:
    """
    Fetch one Omnigent session snapshot.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: Parsed JSON snapshot.
    :raises httpx.HTTPError: If Omnigent returns a non-2xx status.
    :raises RuntimeError: If the response body is not a JSON object.
    """
    resp = await wait_out_rate_limits(
        lambda: client.get(f"/v1/sessions/{url_component(session_id)}")
    )
    resp.raise_for_status()
    return _parse_json_response(resp, context=f"session {session_id!r} snapshot")


async def _maybe_mirror_external_session_id(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
) -> bool | None:
    """
    Mirror Claude's native session id onto the Omnigent conversation row.

    Reads the latest captured Claude-native session id from the
    bridge state file and, if present, PATCHes
    ``external_session_id`` on the Omnigent conversation. Best-effort: a
    transient HTTP failure logs a warning and returns ``False`` so
    the caller retries after a backoff. Once the PATCH succeeds we
    return ``True`` and the caller latches off — the value is
    durable server-side from that point on.

    A 4xx (e.g. the server rejects an attempted overwrite of an
    already-set different value) also latches off — the divergence
    is logged loudly but retrying would just hammer the server.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory; the source of
        the captured Claude session id.
    :returns: ``True`` once mirroring is finished (or has been
        determined to be unrecoverable); ``False`` after a transient
        failure, to retry after a backoff; ``None`` when no Claude
        session id has been captured yet, to check again next poll.
    """
    claude_sid = read_claude_session_id(bridge_dir)
    if claude_sid is None:
        return None
    try:
        await _patch_external_session_id(
            client,
            session_id=session_id,
            external_session_id=claude_sid,
        )
    except httpx.HTTPStatusError as exc:
        # 4xx means the server rejected the write outright (e.g.
        # overwrite conflict or schema validation). Retrying won't
        # help; latch off and let the operator see the log.
        if 400 <= exc.response.status_code < 500:
            _logger.warning(
                "AP rejected external_session_id PATCH (%s); session=%s claude_sid=%s",
                exc.response.status_code,
                session_id,
                claude_sid,
                extra={"session_id": session_id},
            )
            return True
        _logger.warning(
            "Transient Omnigent error PATCHing external_session_id (%s); session=%s — will retry",
            exc.response.status_code,
            session_id,
            extra={"session_id": session_id},
        )
        return False
    except httpx.HTTPError:
        _logger.warning(
            "Transient transport error PATCHing external_session_id; session=%s — will retry",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    return True


def reset_transcript_forward_state(bridge_dir: Path, *, reset_hooks: bool = True) -> None:
    """
    Remove the durable transcript-forward cursor for a fresh launch.

    :param bridge_dir: Native Claude bridge directory.
    :param reset_hooks: Whether to also remove the hook cursor. Keep
        ``False`` after consuming a ``/clear`` hook so the same clear
        record is not processed again.
    :returns: None.
    """
    filenames = [
        _FORWARDER_STATE_FILE,
        "transcript_forwarder.pause.json",
    ]
    if reset_hooks:
        filenames.append(_HOOK_STATE_FILE)
    for filename in filenames:
        with contextlib.suppress(FileNotFoundError):
            (bridge_dir / filename).unlink()


async def _ensure_hook_state(
    bridge_dir: Path,
    *,
    start_at_end: bool,
    session_id: str,
) -> HookForwardState:
    """
    Return the hook cursor state, seeding it on first use.

    :param bridge_dir: Native Claude bridge directory.
    :param start_at_end: When ``True`` and no prior cursor exists,
        start after the current complete hook records so prior records
        (e.g. an earlier ``Stop`` from a stale session) are not
        re-published on reattach while a partial trailing record can
        still complete and be read.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``. Used for stale-cursor diagnostics.
    :returns: The cursor state to use for the next hook poll.
    """
    state = _read_hook_state(bridge_dir)
    if state is not None:
        return _validated_hook_state(bridge_dir, state, session_id=session_id)
    byte_offset = 0
    if start_at_end:
        byte_offset = await asyncio.to_thread(_hook_end_offset, bridge_dir)
    state = HookForwardState(
        event_cursor=0,
        byte_offset=byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(bridge_dir / _HOOKS_FILE, byte_offset),
    )
    await _write_hook_state_async(bridge_dir, state)
    return state


def _compaction_status_for_record(record: ClaudeHookRecord) -> str | None:
    """
    Map a hook record to a compaction-status value, if it is one.

    Claude Code brackets a compaction with two hooks the forwarder
    translates into ``external_compaction_status`` events:

    * ``PreCompact`` → ``"in_progress"`` — fires right before Claude
      compacts (manual ``/compact`` or automatic context overflow).
    * ``SessionStart`` with ``source == "compact"`` → ``"completed"``
      — fires when Claude resumes on the freshly-compacted context.
      (Claude Code has no dedicated post-compaction hook, so the
      ``source == "compact"`` SessionStart is the completion signal.)

    Other ``SessionStart`` sources (``startup`` / ``resume`` /
    ``clear``) are not compaction and return ``None``.

    :param record: One parsed hook JSONL record.
    :returns: ``"in_progress"``, ``"completed"``, or ``None`` when the
        record is not a compaction boundary.
    """
    if record.event_name == "PreCompact":
        return "in_progress"
    if record.event_name == "SessionStart" and record.source == "compact":
        return "completed"
    return None


async def _forward_available_status_events(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    state: HookForwardState,
    retry_tracker: _PostRetryTracker,
    dedupe: _ForwardDedupeState,
    task_subjects: dict[str, str],
    task_statuses: dict[str, str],
    task_order: list[str],
    compaction_retry_tracker: _PostRetryTracker | None = None,
    response_id: str | None = None,
    diagnostic_health: Callable[[], FailureContext] | None = None,
    hooks_cutoff_byte_offset: int | None = None,
) -> HookForwardState:
    """
    Forward currently available hook events as ``session.status``.

    Maps ``Stop`` → ``idle`` and ``StopFailure`` → ``failed`` via
    ``POST /v1/sessions/{id}/events`` with type ``external_session_status``
    — the authoritative turn-end edges that drive sub-agent terminal
    delivery (see :data:`_HOOK_EVENT_TO_STATUS`). ``running`` stays
    PTY-derived (the pane-activity watcher drives the UI badge). Other hook
    event names advance the cursor without emitting (no status meaning).

    Also forwards native task state changes (``TaskCreated``,
    ``TaskCompleted``, ``PostToolUse``/``TaskUpdate``) and
    ``PostToolUse``/``TodoWrite`` todo updates as
    ``external_session_todos`` events. The ``task_subjects``,
    ``task_statuses``, and ``task_order`` dicts are mutated in-place
    to accumulate per-session task state across polls.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param state: Current hook cursor state.
    :param retry_tracker: In-memory retry/backoff tracker for hook
        status posts.
    :param compaction_retry_tracker: Shared retry/backoff tracker for local
        compaction snapshot reads; ``retry_tracker`` when omitted.
    :param dedupe: Mutable per-session baseline; turn-end edges record
        the ended turn's id on it as a pending settle (scheduled-wake
        detection — see :func:`_promote_pending_settle`).
    :param task_subjects: Mutable map of task_id → subject text for the
        native task system, e.g. ``{"1": "Create folder 'abc'"}``.
        Updated in-place from ``TaskCreated`` hook events.
    :param task_statuses: Mutable map of task_id → status string for the
        native task system, e.g. ``{"1": "in_progress", "2": "pending"}``.
        Updated in-place from ``TaskCreated``, ``TaskCompleted``, and
        ``PostToolUse``/``TaskUpdate`` hook events.
    :param task_order: Mutable ordered list of task ids in creation order,
        e.g. ``["1", "2", "3"]``. Appended in-place from ``TaskCreated``
        events. Used to render the task list in a stable order.
    :param response_id: Active turn's response id, stamped on the
        ``Stop``→``idle`` / ``StopFailure``→``failed`` edges so ap-web
        closes the streaming ``activeResponse`` opened by the matching
        turn-start ``running`` edge. ``None`` when no turn id is known
        (the status still posts, just without a turn association).
    :param diagnostic_health: Latest metadata-only diagnostic follower snapshot.
    :param hooks_cutoff_byte_offset: Hooks-file size taken before this poll's
        transcript read; only records ending at or before it are forwarded, so a
        ``Stop`` written mid-poll waits until its reply is mirrored. ``None``
        forwards every available record.
    :returns: Updated state. On post failure, returns the last
        durable state so successfully-posted statuses are not
        retried and the failing event is retried later.
    """
    if compaction_retry_tracker is None:
        compaction_retry_tracker = retry_tracker
    result = await asyncio.to_thread(_read_hook_events_for_state, bridge_dir, state)
    # Read all session ids ever pinned to this bridge so a rotation race
    # (batch spans the old id's StopFailure and the new SessionStart)
    # does not drop the parent's own failure as a subagent event.
    parent_claude_session_ids = read_seen_claude_session_ids(bridge_dir)
    # Hold records written after the transcript read for the next poll.
    if hooks_cutoff_byte_offset is not None:
        filtered = [r for r in result.records if (r.byte_offset or 0) <= hooks_cutoff_byte_offset]
        if filtered != result.records:
            cursor = filtered[-1].event_cursor if filtered else state.event_cursor
            offset = filtered[-1].byte_offset if filtered else (state.byte_offset or 0)
            result = replace(result, records=filtered, event_cursor=cursor, byte_offset=offset)
    if not result.records:
        if result.event_cursor == state.event_cursor and result.byte_offset == (
            state.byte_offset or 0
        ):
            return state
        durable = HookForwardState(
            event_cursor=result.event_cursor,
            byte_offset=result.byte_offset,
            cursor_fingerprint=_jsonl_cursor_fingerprint(
                bridge_dir / _HOOKS_FILE, result.byte_offset
            ),
        )
        await _write_hook_state_async(bridge_dir, durable)
        return durable
    superseded_failures = _superseded_failure_cursors(result.records, parent_claude_session_ids)
    durable = state
    for record in result.records:
        status = _HOOK_EVENT_TO_STATUS.get(record.event_name or "")
        next_durable = HookForwardState(
            event_cursor=record.event_cursor,
            byte_offset=record.byte_offset,
            cursor_fingerprint=_jsonl_cursor_fingerprint(
                bridge_dir / _HOOKS_FILE, record.byte_offset
            ),
        )
        # Subagent lifecycle hooks land in the same hooks.jsonl as parent
        # events because subagent processes inherit the parent's hook
        # settings. With running/idle now PTY-derived, the only mapped
        # status left is ``StopFailure`` → ``failed``: a subagent's
        # failure must NOT flip the parent session to ``failed`` — the
        # parent turn is still running while it awaits the Agent tool
        # result.
        if status is not None and _is_subagent_hook_record(
            record, parent_claude_session_ids=parent_claude_session_ids
        ):
            if status == "failed":
                try:
                    _logger.info(
                        "Claude native subagent failure suppressed; session=%s",
                        session_id,
                        extra=debug_event(
                            "native_failure_observed",
                            session_id=session_id,
                            response_id=response_id,
                            **failure_log_attributes(
                                _stop_failure_context(
                                    record,
                                    session_id=session_id,
                                    parent_claude_session_ids=parent_claude_session_ids,
                                    diagnostic_health=diagnostic_health,
                                )
                            ),
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - telemetry must not affect status
                    _logger.debug(
                        "Claude subagent failure telemetry failed: %s", type(exc).__name__
                    )
            _logger.debug(
                "Skipping subagent hook status; session=%s event=%s status=%s transcript=%s",
                session_id,
                record.event_name,
                status,
                record.transcript_path,
                extra={"session_id": session_id},
            )
            durable = next_durable
            await _write_hook_state_async(bridge_dir, durable)
            continue
        retry_key = f"hook:{record.event_cursor}:{record.byte_offset}:{status}"
        if record.event_cursor in superseded_failures:
            # Preserve the historical failure without failing the newer completed turn.
            try:
                context = _stop_failure_context(
                    record,
                    session_id=session_id,
                    parent_claude_session_ids=parent_claude_session_ids,
                    diagnostic_health=diagnostic_health,
                )
                context.update(
                    failure_decision="superseded", suppression_reason="later_completed_parent_turn"
                )
                _logger.info(
                    "Claude failure superseded by a later completed parent turn; session=%s",
                    session_id,
                    extra=debug_event(
                        "native_failure_observed",
                        session_id=session_id,
                        **failure_log_attributes(context),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - telemetry cannot block status forwarding
                _logger.debug("Claude historical failure telemetry failed: %s", type(exc).__name__)
            retry_tracker.discard(retry_key)
            durable = next_durable
            await _write_hook_state_async(bridge_dir, durable)
            continue
        if status is None:
            if record.event_name == "UserPromptSubmit" and not _is_subagent_hook_record(
                record, parent_claude_session_ids=parent_claude_session_ids
            ):
                dedupe.prompt_submit_cursor = record.event_cursor
                dedupe.api_retry_report_id = None
                with contextlib.suppress(Exception):
                    # This proves Claude saw a submit; later hooks can still block the turn.
                    _logger.info(
                        "Claude UserPromptSubmit observed; "
                        "session=%s hook_cursor=%s recorded_at=%s",
                        session_id,
                        record.event_cursor,
                        record.recorded_at,
                        extra=debug_event(
                            "claude_native_prompt_submit_hook",
                            session_id=session_id,
                            claude_session_id=record.claude_session_id,
                            hook_cursor=record.event_cursor,
                            hook_recorded_at=record.recorded_at,
                        ),
                    )
            if (
                record.event_name == "SessionStart"
                and record.source == "startup"
                and record.model is not None
                and dedupe.observed_model is None
                and not _is_subagent_hook_record(
                    record, parent_claude_session_ids=parent_claude_session_ids
                )
            ):
                # Launch report for panes whose statusLine never runs; later
                # statusLine or transcript observations still win.
                await _post_model_change_if_new(
                    client,
                    session_id=session_id,
                    dedupe=dedupe,
                    model=record.model,
                    rate_limit_gate=retry_tracker.rate_limit_gate,
                )
            # Compaction boundary (PreCompact / SessionStart source=compact)
            # → forward as a compaction-status event so the web UI brackets
            # Claude's real terminal compaction with its spinner. Best-effort:
            # advance the cursor on failure so one failed post doesn't stall
            # the rest of the hook stream.
            compaction_status = _compaction_status_for_record(record)
            if compaction_status is not None:
                status_key = (
                    f"{record.event_cursor}:{record.recorded_at}:{next_durable.cursor_fingerprint}"
                )
                if durable.posted_compaction_status_key != status_key:
                    try:
                        await _post_external_compaction_status(
                            client,
                            session_id=session_id,
                            status=compaction_status,
                        )
                    except httpx.HTTPError:
                        _logger.warning(
                            "Failed to forward Claude compaction status; "
                            "session=%s event_cursor=%s status=%s",
                            session_id,
                            record.event_cursor,
                            compaction_status,
                            exc_info=True,
                            extra={"session_id": session_id},
                        )
                    else:
                        # Snapshot retries hold the cursor, but must not replay
                        # an acknowledged UI notification, even after restart.
                        durable = replace(durable, posted_compaction_status_key=status_key)
                        await _write_hook_state_async(bridge_dir, durable)
                if compaction_status == "in_progress":
                    # ``PreCompact`` mints a durable pending token that the
                    # completion signal (transcript ``isCompactSummary`` or
                    # this hook's ``SessionStart source=compact``) consumes,
                    # so exactly one boundary persists per compaction. Keyed
                    # by ``event_cursor`` so the pre-items prescan (which may
                    # already have minted this same edge this poll) and this
                    # phase converge on one token, never two.
                    await _note_precompact(
                        bridge_dir,
                        claude_session_id=record.claude_session_id,
                        transcript_path=(
                            str(record.transcript_path)
                            if record.transcript_path is not None
                            else None
                        ),
                        event_cursor=record.event_cursor,
                        recorded_at=record.recorded_at,
                    )
                elif compaction_status == "completed":
                    # Secondary, best-effort persist. The transcript's
                    # ``isCompactSummary`` record is the primary, durable
                    # persister (it carries the summary text and always
                    # fires — this hook is flaky). Persist here if the
                    # pending token is still unconsumed; on failure leave the
                    # token set so the transcript path still completes it.
                    seq = await _consume_pending_compaction(
                        bridge_dir,
                        claude_session_id=record.claude_session_id,
                        transcript_path=(
                            str(record.transcript_path)
                            if record.transcript_path is not None
                            else None
                        ),
                    )
                    summary_not_before: float | None = None
                    if seq is None:
                        # No pending token: either the transcript path already
                        # persisted this boundary (a trailing ack to absorb),
                        # or the ``PreCompact`` was dropped / the forwarder
                        # attached after it fired. The legacy
                        # standalone-completion safety must still persist
                        # exactly one boundary in the latter case, or resume
                        # reloads the full pre-compaction history.
                        seq = await _claim_standalone_completion(bridge_dir)
                    else:
                        # Only a boundary written after this ``PreCompact`` fired
                        # belongs to the compaction being completed.
                        summary_not_before = await _pending_compaction_seen_at(bridge_dir, seq)
                    if seq is not None:
                        # Persist the boundary with the SAME hold-cursor +
                        # backoff discipline as the transcript path (P2-2). A
                        # transient POST failure must not advance past this
                        # completion hook and lose the boundary: for a genuine
                        # hook-only standalone compaction no transcript summary
                        # will ever arrive to retry it. Hold the hook cursor at
                        # this record and retry next poll; the pending token
                        # (minted here or by ``_claim_standalone_completion``)
                        # makes the retry idempotent — the re-seen hook
                        # re-consumes the same seq rather than minting a new
                        # one. Exhausted permanent failures drop the boundary
                        # and advance so a hard rejection can't wedge the hook
                        # stream forever.
                        retry_key = f"compaction-hook:{record.event_cursor}"
                        if retry_tracker.retry_delay_s(retry_key) is not None:
                            return durable
                        snapshot_retry_key = f"compaction-snapshot:{seq}"
                        if compaction_retry_tracker.retry_delay_s(snapshot_retry_key) is not None:
                            return durable
                        try:
                            await _persist_native_compaction_item(
                                client,
                                session_id=session_id,
                                bridge_dir=bridge_dir,
                                summary_not_before=summary_not_before,
                                allow_snapshot_fallback=compaction_retry_tracker.snapshot_fallback_due(
                                    snapshot_retry_key
                                ),
                            )
                        except _CompactionSnapshotError:
                            decision = compaction_retry_tracker.record_snapshot_failure(
                                snapshot_retry_key,
                                max_attempts=_COMPACTION_SNAPSHOT_MAX_FAILURES,
                            )
                            _logger.warning(
                                "Failed to read Claude compaction snapshot (hook path); "
                                "session=%s seq=%s attempt=%s next_retry_s=%.3f",
                                session_id,
                                seq,
                                decision.attempts,
                                decision.delay_s,
                                exc_info=True,
                                extra={"session_id": session_id},
                            )
                            return durable
                        except httpx.HTTPError as exc:
                            items_read_error = isinstance(exc, _CompactionItemsReadError)
                            http_exc = exc.cause if items_read_error else exc
                            if not items_read_error and post_may_have_been_delivered(http_exc):
                                # Ambiguous delivery: the boundary may already
                                # be committed. Mark persisted and advance
                                # rather than risk a duplicate on retry.
                                _logger.warning(
                                    "Ambiguous compaction boundary POST (hook path) for %s "
                                    "(may be committed); marking persisted to avoid a "
                                    "duplicate boundary; seq=%s",
                                    session_id,
                                    seq,
                                    exc_info=True,
                                )
                                retry_tracker.clear(retry_key, delivered=False)
                                compaction_retry_tracker.clear_snapshot_failure(snapshot_retry_key)
                                await _mark_compaction_persisted(bridge_dir, seq)
                            else:
                                decision = retry_tracker.record_failure(
                                    retry_key, http_exc, session_id=session_id
                                )
                                if decision.exhausted:
                                    _logger.error(
                                        "Dropping compaction boundary (hook path) after "
                                        "%s; session=%s seq=%s "
                                        "attempts=%s http_status=%s; leaving pending "
                                        "token for a possible transcript-path retry",
                                        _exhausted_cause(decision),
                                        session_id,
                                        seq,
                                        decision.attempts,
                                        _http_status_for_log(http_exc),
                                        extra={"session_id": session_id},
                                    )
                                    # Fall through to advance the cursor.
                                else:
                                    _logger.warning(
                                        "Failed to persist compaction boundary (hook path); "
                                        "session=%s seq=%s attempt=%s "
                                        "permanent=%s next_retry_s=%.3f http_status=%s",
                                        session_id,
                                        seq,
                                        decision.attempts,
                                        decision.permanent,
                                        decision.delay_s,
                                        _http_status_for_log(http_exc),
                                        exc_info=True,
                                        extra={"session_id": session_id},
                                    )
                                    return durable
                        except Exception:
                            # Non-HTTP failure (e.g. reading Claude session
                            # messages). Hold the cursor and retry next poll.
                            _logger.warning(
                                "Unexpected error persisting compaction boundary "
                                "(hook path) for %s; seq=%s; holding cursor for retry",
                                session_id,
                                seq,
                                exc_info=True,
                            )
                            return durable
                        else:
                            retry_tracker.clear(retry_key)
                            compaction_retry_tracker.clear_snapshot_failure(snapshot_retry_key)
                            await _mark_compaction_persisted(bridge_dir, seq)
                durable = next_durable
                await _write_hook_state_async(bridge_dir, durable)
                continue
            # Handle native task system events (TaskCreated, TaskCompleted,
            # PostToolUse/TaskUpdate). Mutate the caller-owned maps in-place
            # so task state accumulates across multiple polls within a session.
            native_todos_changed = False
            if record.event_name == "TaskCreated" and record.task_id is not None:
                if record.task_id not in task_subjects:
                    task_order.append(record.task_id)
                if record.task_subject is not None:
                    task_subjects[record.task_id] = record.task_subject
                task_statuses[record.task_id] = "pending"
                native_todos_changed = True
            elif record.event_name == "TaskCompleted" and record.task_id is not None:
                task_statuses[record.task_id] = "completed"
                native_todos_changed = True
            elif (
                record.event_name == "PostToolUse"
                and record.task_id is not None
                and record.task_status is not None
            ):
                # PostToolUse/TaskUpdate — update status only; subject
                # already in map from the TaskCreated event.
                task_statuses[record.task_id] = record.task_status
                native_todos_changed = True

            # Forward todo updates from PostToolUse/TodoWrite hook events.
            # Best-effort: log and advance the cursor on failure so a
            # single failed post doesn't stall hook processing.
            todos_to_post: list[dict[str, object]] | None = None
            if record.todos is not None:
                todos_to_post = record.todos
            elif native_todos_changed and task_order:
                todos_to_post = [
                    {
                        # Claude's task ID keeps a renamed task the same task.
                        "id": tid,
                        "content": task_subjects.get(tid, tid),
                        "status": task_statuses.get(tid, "pending"),
                        # activeForm is the gerund form used by Claude's TodoWrite tool.
                        # Native task hooks don't provide it, so we intentionally
                        # reuse the content string here. TodoPanel reads activeForm
                        # for in-progress items when it differs from content, so
                        # keeping them equal suppresses duplicate rendering.
                        "activeForm": task_subjects.get(tid, tid),
                    }
                    for tid in task_order
                ]
            if todos_to_post is not None:
                try:
                    await _post_external_session_todos(
                        client,
                        session_id=session_id,
                        todos=todos_to_post,
                    )
                except httpx.HTTPError:
                    _logger.warning(
                        "Failed to forward Claude todos from hook; session=%s event_cursor=%s",
                        session_id,
                        record.event_cursor,
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
            durable = next_durable
            await _write_hook_state_async(bridge_dir, durable)
            continue
        if retry_tracker.retry_delay_s(retry_key) is not None:
            return durable
        failure_context: FailureContext | None = None
        transcript_context: FailureContext | None = None
        status_response_id = response_id
        if status == "failed":
            failure_context_phase = "transcript_lookup"
            try:
                transcript_context_state = "hook_details_present"
                if record.failure_message is None:
                    (
                        transcript_context,
                        transcript_context_state,
                        error_response_id,
                    ) = await asyncio.to_thread(
                        _transcript_api_error_for_hook,
                        bridge_dir,
                        record,
                        response_id,
                        (dedupe.pending_settled_response_id, dedupe.settled_response_id),
                    )
                    if error_response_id is not None:
                        status_response_id = error_response_id
                failure_context_phase = "context_assembly"
                failure_context = _stop_failure_context(
                    record,
                    session_id=session_id,
                    parent_claude_session_ids=parent_claude_session_ids,
                    diagnostic_health=diagnostic_health,
                    transcript_context=transcript_context,
                    transcript_context_state=transcript_context_state,
                )
            except Exception as exc:  # noqa: BLE001 - telemetry must not prevent status delivery
                # Keep the hook's identity when richer evidence cannot be collected.
                failure_context = normalize_failure_context(
                    {
                        "failure_id": native_failure_id(
                            "claude_hook",
                            session_id,
                            record.claude_session_id,
                            record.agent_id,
                            record.event_cursor,
                            record.byte_offset,
                            record.recorded_at,
                        ),
                        "failure_source": "claude_hook",
                        "native_harness": "claude-native",
                        "native_error_category": record.failure_category,
                        "native_session_id": record.claude_session_id,
                        "native_agent_id": record.agent_id,
                        "native_hook_event": record.event_name,
                        "native_hook_cursor": record.event_cursor,
                        "native_hook_offset": record.byte_offset,
                        "native_hook_recorded_at": record.recorded_at,
                        "runner_version": VERSION,
                        "failure_context_error_type": type(exc).__name__,
                        "failure_context_error_phase": failure_context_phase,
                    }
                )
                _logger.debug("Claude hook failure telemetry failed: %s", type(exc).__name__)
        boundary = None
        if (
            armed(session_id)
            and record.event_name == "Stop"
            and record.completion_anchor is not None
            and record.transcript_path == read_transcript_path(bridge_dir)
        ):
            boundary = await asyncio.to_thread(
                dedupe.input_boundaries.candidate,
                str(record.transcript_path),
                record.completion_anchor,
                sandboxed_transcript_root(bridge_dir),
            )
            observe(session_id, "claude_boundary", boundary)
        # A failed post re-reads this hook record, so its retries share this id; a
        # turn whose API-retry failure was posted first ends as that report again.
        report_id = (
            dedupe.api_retry_report_id
            or f"hook:{record.event_cursor}:{record.byte_offset}:{record.recorded_at}"
        )
        try:
            await post_external_session_status(
                client,
                session_id=session_id,
                status=status,
                response_id=status_response_id,
                report_id=report_id,
                # The ``Stop`` hook fires exactly once per finished turn and
                # never on an interrupt, so its ``idle`` edge is a confirmed
                # turn completion, unlike quiescence-derived idles.
                turn_completed=True if status == "idle" else None,
                # Only the ``Stop`` (idle) edge carries an authoritative
                # background-shell count — ``0`` clears the tally, ``N`` sets it.
                # This is the one thing the status file cannot report: its
                # ``shell`` literal is a boolean, and the indicator renders a
                # number. ``StopFailure`` (failed) clears it on the server
                # regardless, so leave its count off the wire.
                background_task_count=(
                    None if status == "failed" else record.background_task_count
                ),
                # Detail rides alongside the count on the same ``Stop`` edge so
                # the UI can name the shells. Dropped on ``failed`` for the same
                # reason as the count (the server clears the tally there).
                background_tasks=(None if status == "failed" else record.background_tasks),
                failure_detail=_stop_failure_detail(
                    record, session_id=session_id, transcript_context=transcript_context
                )
                if status == "failed"
                else None,
                failure_context=failure_context,
                # The Stop hook may arrive before its final transcript item is mirrored.
                output=record.completion_output if status == "idle" else None,
            )
        except httpx.HTTPError as exc:
            turn = dedupe.turn_output_sources
            refused = dedupe.refused_turn_report
            # Any failure: a refusal whose answer is lost still left its record on the runner.
            if turn and (refused is None or refused[1] != report_id):
                # Its retries come after later reads: keep the turn it ended.
                dedupe.refused_turn_report = (turn, report_id)
            # A hook status is retried until it lands: it has no dead letter to keep it in.
            decision = retry_tracker.record_failure(
                retry_key, exc, session_id=session_id, give_up_after_budget=False
            )
            if decision.exhausted:
                _logger.error(
                    "Dropping Claude hook status after %s; "
                    "session=%s event_cursor=%s status=%s "
                    "attempts=%s http_status=%s",
                    _exhausted_cause(decision),
                    session_id,
                    record.event_cursor,
                    status,
                    decision.attempts,
                    _http_status_for_log(exc),
                    extra={"session_id": session_id},
                )
                # Only the hand-off to the parent failed; this session's own turn did not.
                if status != "failed" and not _is_subagent_delivery_not_confirmed(exc):
                    await _post_forwarder_failed_status(
                        client,
                        session_id=session_id,
                        reason=f"hook status {status} rejected",
                        source_id=retry_key,
                        http_error=exc,
                        response_id=status_response_id,
                    )
                durable = next_durable
                await _write_hook_state_async(bridge_dir, durable)
                continue
            _logger.warning(
                "Failed to forward Claude hook status; session=%s event_cursor=%s "
                "status=%s attempt=%s permanent=%s "
                "next_retry_s=%.3f http_status=%s",
                session_id,
                record.event_cursor,
                status,
                decision.attempts,
                decision.permanent,
                decision.delay_s,
                _http_status_for_log(exc),
                exc_info=True,
                extra={"session_id": session_id},
            )
            return durable
        with contextlib.suppress(Exception):
            _logger.info(
                "Claude native hook status forwarded: session=%s status=%s "
                "source=%s background_tasks=%s",
                session_id,
                status,
                record.event_name,
                record.background_task_summary,
                extra={"session_id": session_id},
            )
        retry_tracker.clear(retry_key)
        if status_response_id is not None and not _is_blocked_stop_edge(record, dedupe):
            # The turn ended — record its id as a pending settle so a later
            # assistant entry still inheriting it is marked as a scheduled
            # wake (see _promote_pending_settle and the bridge parser).
            dedupe.pending_settled_response_id = status_response_id
            dedupe.pending_settled_at = record.recorded_at
        durable = next_durable
        await _write_hook_state_async(
            bridge_dir,
            durable,
            pending_settled_response_id=dedupe.pending_settled_response_id,
            pending_settled_at=dedupe.pending_settled_at,
        )
    durable = HookForwardState(
        event_cursor=result.event_cursor,
        byte_offset=result.byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(bridge_dir / _HOOKS_FILE, result.byte_offset),
    )
    await _write_hook_state_async(bridge_dir, durable)
    return durable


async def _ensure_state_for_transcript(
    *,
    bridge_dir: Path,
    state: TranscriptForwardState | None,
    transcript_path: Path,
    start_at_end: bool,
    session_id: str,
    start_at_offset: int | None = None,
) -> TranscriptForwardState:
    """
    Return a cursor state compatible with the observed transcript.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Existing cursor state, or ``None``.
    :param transcript_path: Current transcript path from hooks.
    :param start_at_end: Whether a missing cursor should skip the
        transcript's existing lines. Only consulted when
        *start_at_offset* is ``None``.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``. Used for stale-cursor diagnostics.
    :param start_at_offset: Exact byte length of a prefix this launch
        synthesized itself, e.g. ``5920``. Takes precedence over
        *start_at_end* — see the seeding comment below for why a measured
        prefix is required rather than a live ``stat``.
    :returns: Cursor state for ``transcript_path``.
    """
    if state is not None and state.transcript_path == transcript_path:
        validated = _validated_transcript_state(
            state,
            session_id=session_id,
            transcript_root=sandboxed_transcript_root(bridge_dir),
        )
        if validated != state:
            await _write_forward_state_async(bridge_dir, validated)
        return validated
    disk_state = _read_forward_state(bridge_dir)
    if disk_state is not None and disk_state.transcript_path == transcript_path:
        validated = _validated_transcript_state(
            disk_state,
            session_id=session_id,
            transcript_root=sandboxed_transcript_root(bridge_dir),
        )
        if validated != disk_state:
            await _write_forward_state_async(bridge_dir, validated)
        return validated
    # Claude moves the transcript on EnterWorktree/ExitWorktree (into the new
    # cwd's project dir). The bytes before the cursor are unchanged, so keep
    # tailing from the same offset instead of re-seeding at byte 0 or EOF.
    for cursor in (state, disk_state):
        if cursor is None or cursor.byte_offset is None or cursor.cursor_fingerprint is None:
            continue
        if cursor.transcript_path.name != transcript_path.name:
            continue
        try:
            fingerprint = _jsonl_cursor_fingerprint(
                transcript_path,
                cursor.byte_offset,
                missing_ok=False,
                transcript_root=sandboxed_transcript_root(bridge_dir),
            )
        except FileNotFoundError:
            # Keep the relocation proof while the advertised path is unavailable.
            return cursor
        if fingerprint == cursor.cursor_fingerprint:
            moved = replace(cursor, transcript_path=transcript_path)
            await _write_forward_state_async(bridge_dir, moved)
            return moved
    byte_offset = 0
    if start_at_offset is not None:
        # Cold resume: the caller wrote the prefix and measured it before
        # launching Claude, so skip exactly that and nothing else.
        #
        # Seeding from a live ``stat`` here loses messages. Resolving
        # ``transcript_path`` requires Claude to boot and fire its first hook,
        # and the executor's ``inject_user_message`` waits on the same boot —
        # the two are unordered, so the paste routinely wins. Whatever Claude
        # wrote in that window (the user's prompt included) then sits *behind*
        # the seeded cursor and is skipped for the session's lifetime: visible
        # in the TUI pane, absent from the Omnigent DB, with no error anywhere.
        end_offset = await asyncio.to_thread(
            _transcript_end_offset, transcript_path, sandboxed_transcript_root(bridge_dir)
        )
        byte_offset = min(start_at_offset, end_offset)
    elif start_at_end:
        # Reattach: nothing was synthesized, so the whole existing transcript
        # is content Omnigent already holds and a live end-offset is correct.
        byte_offset = await asyncio.to_thread(
            _transcript_end_offset, transcript_path, sandboxed_transcript_root(bridge_dir)
        )
    state = TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=byte_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(
            transcript_path, byte_offset, transcript_root=sandboxed_transcript_root(bridge_dir)
        ),
    )
    await _write_forward_state_async(bridge_dir, state)
    return state


async def _cancel_subagent_forward_task(
    task: asyncio.Task[SubagentForwardState] | None,
) -> None:
    """Cancel and best-effort drain the independent child-history worker."""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        # Cancellation is expected after task.cancel().
        return
    except Exception:
        _logger.exception("Claude child-history worker failed during cleanup")


def _is_blocked_stop_edge(record: ClaudeHookRecord, dedupe: _ForwardDedupeState) -> bool:
    """
    Whether a Stop edge belongs to a stop that a Stop hook blocked.

    Claude writes the feedback prompt only after every Stop hook, including
    Omnigent's, has exited, so a blocked Stop's edge is recorded before it.

    :param record: Hook record being forwarded.
    :param dedupe: Per-session state holding the latest feedback time.
    :returns: ``True`` when the edge must not settle its turn.
    """
    feedback_at = dedupe.stop_hook_feedback_at
    return (
        record.event_name == "Stop"
        and record.recorded_at is not None
        and feedback_at is not None
        and record.recorded_at < feedback_at + TRANSCRIPT_TIMESTAMP_RESOLUTION_S
    )


def _promote_pending_settle(
    dedupe: _ForwardDedupeState,
    items: list[ClaudeTranscriptItem],
    *,
    transcript_path: Path,
    byte_offset: int,
    transcript_root: Path | None = None,
) -> bool:
    """
    Activate a pending turn settle once the transcript is quiescent.

    The turn's final assistant message can surface after its ``Stop`` edge,
    and a late tool result can appear in the same tail. Promote only when a
    batch carries no item at all for the pending turn: any activity
    means its tail may still be in flight, and promoting then would
    mis-mark the tail as a scheduled wake. A missing transcript or an
    unfinished trailing record is not evidence of quiescence.

    :param dedupe: Mutable per-session dedupe/latch state.
    :param items: Transcript items read this poll (may be empty).
    :param transcript_path: Transcript file that supplied the batch.
    :param byte_offset: Offset after the last complete record read.
    :param transcript_root: A sandboxed session's transcript root; a refused file
        isn't quiescent.
    :returns: ``True`` when the pending settle was activated.
    """
    pending = dedupe.pending_settled_response_id
    if pending is None:
        return False
    if any(item.response_id == pending for item in items):
        return False
    try:
        if stat_transcript(transcript_path, transcript_root).st_size != byte_offset:
            return False
    except FileNotFoundError:
        return False
    except OSError:
        if transcript_root is None:
            raise
        return False
    dedupe.settled_response_id = pending
    dedupe.settled_at = dedupe.pending_settled_at
    dedupe.pending_settled_response_id = None
    dedupe.pending_settled_at = None
    return True


def _with_settle_latch(
    state: TranscriptForwardState, dedupe: _ForwardDedupeState
) -> TranscriptForwardState:
    """
    Copy ``state`` with the dedupe's current settle-latch fields.

    :param state: Transcript cursor state to copy.
    :param dedupe: Latch source for both settle fields.
    :returns: The updated state.
    """
    return replace(
        state,
        settled_response_id=dedupe.settled_response_id,
        pending_settled_response_id=dedupe.pending_settled_response_id,
        pending_settled_at=dedupe.pending_settled_at,
        settled_at=dedupe.settled_at,
        stop_hook_feedback_at=dedupe.stop_hook_feedback_at,
    )


def _compact_summary_text(item: ClaudeTranscriptItem) -> str | None:
    """
    Pull the continuation-summary text out of a compact-summary item.

    :param item: A transcript item with ``is_compact_summary`` set.
    :returns: The summary text, or ``None`` when the item carried none.
    """
    content = item.data.get("content")
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts) if parts else None


async def _handle_compact_summary_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    item: ClaudeTranscriptItem,
    retry_tracker: _PostRetryTracker,
    compaction_retry_tracker: _PostRetryTracker | None = None,
) -> bool:
    """
    Persist a durable compaction boundary from a transcript summary record.

    Primary path for the compaction fix. Consumes the pending
    ``PreCompact`` token, and — only when one is pending and unconsumed —
    persists exactly one Omnigent ``compaction`` boundary carrying the
    record's summary text, then marks the sequence persisted so neither
    completion signal re-persists it.

    * No pending token (historical or already-persisted summary, e.g. a
      replay after restart) → nothing to do; report handled so the caller
      advances past the record without forwarding it as a bubble.
    * Pending token present → attempt the boundary persist. On success,
      mark persisted and report handled. On an active retry backoff or a
      hard POST failure, report **not** handled so the caller stops the
      batch with the cursor before this record and retries next poll — the
      summary is never consumed until its boundary is durably stored.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param item: The compact-summary transcript item.
    :param retry_tracker: Retry/backoff tracker; keyed per compaction seq.
    :param compaction_retry_tracker: Shared tracker for local snapshot reads;
        ``retry_tracker`` when omitted.
    :returns: ``True`` when the caller may advance past this record,
        ``False`` when it must be retried later.
    """
    if compaction_retry_tracker is None:
        compaction_retry_tracker = retry_tracker
    seq = await _consume_pending_compaction(
        bridge_dir,
        claude_session_id=None,
        transcript_path=None,
    )
    if seq is None:
        # No correlated pending compaction — a historical/replayed summary,
        # one the hook path already persisted, or a genuine ``PreCompact``
        # miss. Distinguish the benign cases from a true miss so the latter
        # is observable rather than silently dropped, then close any pending
        # completion-ack window (this summary starts a new cycle for the
        # completion hook). Either way, report handled so the caller advances
        # past the record without forwarding it as a bubble.
        state = _read_compaction_state(bridge_dir)
        if state.pending is None and not state.persisted_seqs:
            _compaction_skip_stats.precompact_miss += 1
            # NB: the *_process_total counters are module-global, accumulating
            # across ALL sessions in this forwarder process (reset only on a
            # fresh process / the test seam), not per-session. The session=/
            # session= fields scope THIS skip; the total is process-wide.
            _logger.warning(
                "Skipping isCompactSummary with no pending PreCompact and no "
                "persisted boundary (likely a missed PreCompact hook); "
                "session=%s precompact_miss_process_total=%s",
                session_id,
                _compaction_skip_stats.precompact_miss,
                extra={"session_id": session_id},
            )
        else:
            _compaction_skip_stats.expected_skip += 1
            _logger.debug(
                "Skipping isCompactSummary with no consumable token (expected "
                "replay/dedupe); session=%s expected_skip_process_total=%s",
                session_id,
                _compaction_skip_stats.expected_skip,
                extra={"session_id": session_id},
            )
        await _note_transcript_summary_without_token(bridge_dir)
        return True
    retry_key = f"compaction:{seq}"
    if retry_tracker.retry_delay_s(retry_key) is not None:
        return False
    snapshot_retry_key = f"compaction-snapshot:{seq}"
    if compaction_retry_tracker.retry_delay_s(snapshot_retry_key) is not None:
        return False
    try:
        await _persist_native_compaction_item(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            summary_override=_compact_summary_text(item),
            summary_source_id=item.source_id,
            allow_snapshot_fallback=compaction_retry_tracker.snapshot_fallback_due(
                snapshot_retry_key
            ),
        )
    except _CompactionSnapshotError:
        decision = compaction_retry_tracker.record_snapshot_failure(
            snapshot_retry_key,
            max_attempts=_COMPACTION_SNAPSHOT_MAX_FAILURES,
        )
        _logger.warning(
            "Failed to read Claude compaction snapshot; session=%s seq=%s "
            "attempt=%s next_retry_s=%.3f",
            session_id,
            seq,
            decision.attempts,
            decision.delay_s,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    except _CompactionItemsReadError as exc:
        http_exc = exc.cause
        decision = retry_tracker.record_failure(
            retry_key, http_exc, session_id=session_id, give_up_after_budget=False
        )
        _logger.warning(
            "Failed to read latest compaction boundary item; "
            "session=%s seq=%s attempt=%s permanent=%s next_retry_s=%.3f http_status=%s",
            session_id,
            seq,
            decision.attempts,
            decision.permanent,
            decision.delay_s,
            _http_status_for_log(http_exc),
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    except httpx.HTTPError as exc:
        if post_may_have_been_delivered(exc):
            # Ambiguous delivery: the boundary may already be committed.
            # Mark persisted and advance rather than risk a duplicate
            # boundary — mirrors the item-forwarding ambiguous-failure rule.
            _logger.warning(
                "Ambiguous compaction boundary POST for %s (may be committed); "
                "marking persisted to avoid a duplicate boundary; seq=%s",
                session_id,
                seq,
                exc_info=True,
            )
            retry_tracker.clear(retry_key, delivered=False)
            compaction_retry_tracker.clear_snapshot_failure(snapshot_retry_key)
            await _mark_compaction_persisted(bridge_dir, seq, expect_completion_ack=True)
            return True
        decision = retry_tracker.record_failure(
            retry_key, exc, session_id=session_id, give_up_after_budget=False
        )
        _logger.warning(
            "Failed to persist compaction boundary (transcript path); "
            "session=%s seq=%s attempt=%s permanent=%s next_retry_s=%.3f http_status=%s",
            session_id,
            seq,
            decision.attempts,
            decision.permanent,
            decision.delay_s,
            _http_status_for_log(exc),
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    except Exception:
        # Non-HTTP failure (e.g. reading Claude session messages). Retry.
        _logger.warning(
            "Unexpected error persisting compaction boundary (transcript path) for %s; seq=%s",
            session_id,
            seq,
            exc_info=True,
        )
        return False
    retry_tracker.clear(retry_key)
    compaction_retry_tracker.clear_snapshot_failure(snapshot_retry_key)
    # Transcript path persisted the boundary. A ``SessionStart source=compact``
    # completion hook may still trail this summary for the SAME compaction;
    # arm the completion-ack window so that hook is absorbed, not persisted
    # again as a spurious standalone boundary.
    await _mark_compaction_persisted(bridge_dir, seq, expect_completion_ack=True)
    return True


async def _forward_available_items(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    state: TranscriptForwardState,
    retry_tracker: _PostRetryTracker,
    dedupe: _ForwardDedupeState,
    compaction_retry_tracker: _PostRetryTracker | None = None,
    skip_user_messages: bool = False,
    batch_capability: _SessionEventBatchCapability | None = None,
    end_offset: int | None = None,
    rewind_old_branch: bool = False,
) -> TranscriptForwardState:
    """
    Forward currently available transcript items after ``state``.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param agent_name: Agent/model name to stamp on mirrored output.
    :param state: Current transcript cursor state.
    :param retry_tracker: In-memory retry/backoff tracker for
        transcript item posts.
    :param compaction_retry_tracker: Shared retry/backoff tracker for local
        compaction snapshot reads; ``retry_tracker`` when omitted.
    :param dedupe: Last usage / context-window / model values POSTed;
        mutated in place to suppress duplicate ``external_*`` events.
    :param batch_capability: Whether the server accepts event arrays. With it, a backlog left
        by a failed post goes up in arrays rather than one request per item.
    :param end_offset: Forward only records before this byte offset, the snapshot the
        poll's rewind check looked at; ``None`` forwards to the end.
    :param rewind_old_branch: The read drains what a rewind's old branch wrote before
        the session moves, so a quiet poll posts no context: the gauge describes the
        new branch.
    :returns: The updated transcript cursor state. On post failure it
        is the last durable cursor so retries don't re-post successful
        items.
    """
    if compaction_retry_tracker is None:
        compaction_retry_tracker = retry_tracker
    if dedupe.settled_response_id is None and state.settled_response_id is not None:
        # Restart recovery: adopt the persisted settle so a forwarder
        # restart inside a scheduled-wake gap still marks the wake.
        dedupe.settled_response_id = state.settled_response_id
        dedupe.settled_at = state.settled_at
    if dedupe.stop_hook_feedback_at is None:
        dedupe.stop_hook_feedback_at = state.stop_hook_feedback_at
    if (
        dedupe.pending_settled_response_id is None
        and state.pending_settled_response_id is not None
    ):
        dedupe.pending_settled_response_id = state.pending_settled_response_id
        dedupe.pending_settled_at = state.pending_settled_at
    transcript_root = sandboxed_transcript_root(bridge_dir)
    result = await asyncio.to_thread(
        _read_transcript_items_for_state,
        replace(state, settled_at=dedupe.settled_at),
        agent_name,
        dedupe.settled_response_id,
        dedupe.pending_settled_response_id,
        dedupe.pending_settled_at,
        end_offset,
        *((transcript_root,) if transcript_root is not None else ()),
    )
    items = result.items
    if not items:
        if result.line_cursor == state.line_cursor and result.byte_offset == (
            state.byte_offset or 0
        ):
            # Nothing new to post, so a backlog behind a failed post is drained.
            retry_tracker.draining = False
            # A quiet poll can activate a pending settle once the file is
            # present and its last complete record reaches EOF.
            promoted = _promote_pending_settle(
                dedupe,
                items,
                transcript_path=state.transcript_path,
                byte_offset=result.byte_offset,
                transcript_root=transcript_root,
            )
            if (
                promoted
                or dedupe.pending_settled_response_id != state.pending_settled_response_id
                or dedupe.pending_settled_at != state.pending_settled_at
            ):
                state = _with_settle_latch(state, dedupe)
                await _write_forward_state_async(bridge_dir, state)
            if not rewind_old_branch:
                # Every item is posted, so the gauge can't lead the transcript. Claude can
                # write a turn's final context after the poll that read its last item;
                # without this the ring stays a model call behind until more items arrive.
                await _post_context_usage_if_changed(
                    client,
                    session_id=session_id,
                    bridge_dir=bridge_dir,
                    dedupe=dedupe,
                    latest_usage=None,
                )
            return state
    current_response_id = result.current_response_id
    turn_output = [
        item
        for item in items
        if item.item_type not in ("slash_command", "terminal_command")
        and not (item.item_type == "message" and item.data.get("role") == "user")
    ]
    if turn_output:
        # By source: a later read can give an unmirrored item a later group's response id.
        latest = turn_output[-1].response_id
        dedupe.turn_output_sources = frozenset(
            item.source_id for item in turn_output if item.response_id == latest
        )
    seen_source_ids = list(state.seen_source_ids)
    seen = set(seen_source_ids)
    # This function publishes no session status. Claude's own
    # ``sessions/<pid>.json`` owns the running/idle badge (see
    # :mod:`omnigent.harnesses.claude_native.status_file`), and it reports the turn ending
    # the moment Claude settles. A status edge derived from the transcript can
    # only fire once a poll has parsed assistant output, so it lands *after* the
    # file's ``idle`` on a short turn and re-asserts ``running`` on a session
    # that already finished — the user sees idle → running → idle. Items carry
    # their own ``response_id`` (see :func:`_post_external_conversation_item`),
    # so the transcript's job here is items, not status.
    # A queued prompt or task notification can open the next turn before the failed
    # turn's StopFailure is forwarded; keep that turn's API error until its edge posts.
    ended_response_ids = (dedupe.pending_settled_response_id, dedupe.settled_response_id)
    updated = (
        state
        if state.current_response_id == current_response_id
        or (current_response_id is None and state.current_response_id not in ended_response_ids)
        else replace(state, api_error_context=None, api_error_response_id=None)
    )
    if updated != state:
        await _write_forward_state_async(bridge_dir, updated)
    posted_this_pass = 0
    # A backlog left by a failed post (``retry_tracker.draining``) goes up in arrays. Live items,
    # user messages and compaction boundaries keep the one-request-per-item path below.
    batch: list[ClaudeTranscriptItem] = []
    batch_bytes = 2  # JSON array brackets.

    async def flush_batch() -> bool:
        """Post the queued backlog in one request; False ends this pass with the cursor kept."""
        nonlocal updated, posted_this_pass, batch_bytes
        queued = list(batch)
        batch.clear()
        batch_bytes = 2
        assert batch_capability is not None
        if posted_this_pass:
            await _drain_pause(_DRAIN_ITEM_INTERVAL_S)
        try:
            await _post_external_conversation_item_batch(
                client,
                session_id=session_id,
                items=[_PendingSubagentItem(item=_capped_for_upload(entry)) for entry in queued],
            )
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 422:
                # Servers predating event arrays reject them; the backlog goes one item at a time.
                batch_capability.supported = False
                _logger.info(
                    "Omnigent server does not accept session event arrays; "
                    "forwarding the transcript backlog one item at a time"
                )
                return False
            # The first queued item retries on its own next, under the per-item rules.
            # The batch never gives up an item; its own per-item post does.
            decision = retry_tracker.record_failure(
                f"item:{queued[0].source_id}",
                exc,
                session_id=session_id,
                give_up_after_budget=False,
            )
            _logger.warning(
                "Failed to forward a backlog of Claude transcript items; session=%s items=%s "
                "attempt=%s next_retry_s=%.3f http_status=%s",
                session_id,
                len(queued),
                decision.attempts,
                decision.delay_s,
                _http_status_for_log(exc),
                exc_info=True,
                extra={"session_id": session_id},
            )
            return False
        if batch_capability.supported is None:
            batch_capability.supported = True
        posted_this_pass += 1
        for entry in queued:
            retry_tracker.clear(f"item:{entry.source_id}")
            await _maybe_sync_effort_from_slash_command(client, session_id=session_id, item=entry)
            seen.add(entry.source_id)
            seen_source_ids.append(entry.source_id)
        updated = replace(
            updated,
            transcript_path=state.transcript_path,
            line_cursor=state.line_cursor,
            byte_offset=state.byte_offset,
            current_response_id=current_response_id,
            seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
            cursor_fingerprint=state.cursor_fingerprint,
            settled_response_id=dedupe.settled_response_id,
            pending_settled_response_id=dedupe.pending_settled_response_id,
            pending_settled_at=dedupe.pending_settled_at,
        )
        await _write_forward_state_async(bridge_dir, updated)
        return True

    for item in items:
        if item.source_id in seen:
            continue
        if item.response_id == current_response_id or (
            # Between turns, the ended turn's own output still sets or clears its error.
            current_response_id is None
            and not (item.item_type == "message" and item.data.get("role") == "user")
            and item.response_id not in ended_response_ids
        ):
            context = normalize_failure_context(item.failure_context)
            if context.get("native_api_error_message") is not True:
                context = {}
            # Multiple text blocks from one error record retain its first error detail.
            same_error = (
                context.get("native_record_id") is not None
                and updated.api_error_context is not None
                and context.get("native_record_id")
                == updated.api_error_context.get("native_record_id")
            )
            if not same_error and updated.api_error_context != (context or None):
                updated = replace(
                    updated,
                    api_error_context=context or None,
                    api_error_response_id=item.response_id if context else None,
                    # An error needs its response ID for hooks even if the POST fails.
                    # Ordinary output must not advance it before a wake marker lands.
                    current_response_id=item.response_id
                    if context
                    else updated.current_response_id,
                )
                # Hooks read durable context even when the item's POST is retried.
                # Keep the delivery cursor unchanged until that POST succeeds.
                await _write_forward_state_async(bridge_dir, updated)
        # Compaction boundary (primary, durable path). Claude writes an
        # ``isCompactSummary`` user record immediately after it compacts
        # its own context; that record — not the flaky
        # ``SessionStart source=compact`` hook — is the reliable signal.
        # Persist a durable Omnigent ``compaction`` boundary here (never
        # forward the summary as a user bubble). Correlate to a pending
        # ``PreCompact`` so we don't persist for a historical/replayed
        # summary, and do NOT advance the transcript cursor until the
        # boundary POST succeeds — a failed persist must be retried, not
        # silently skipped, or resume would reload the full pre-compaction
        # history.
        if item.is_compact_summary:
            if batch and not await flush_batch():
                return updated
            handled = await _handle_compact_summary_item(
                client,
                session_id=session_id,
                bridge_dir=bridge_dir,
                item=item,
                retry_tracker=retry_tracker,
                compaction_retry_tracker=compaction_retry_tracker,
            )
            if not handled:
                # Hard persist failure or active backoff — stop the batch
                # here with the cursor before this item so it is retried.
                return updated
            # Post-compaction output continues the SAME turn (the
            # compaction card is the boundary) — drop any settle so the
            # resume is not mis-marked as a scheduled wake.
            dedupe.pending_settled_response_id = None
            dedupe.pending_settled_at = None
            dedupe.settled_response_id = None
            seen.add(item.source_id)
            seen_source_ids.append(item.source_id)
            updated = replace(
                updated,
                transcript_path=state.transcript_path,
                line_cursor=state.line_cursor,
                byte_offset=state.byte_offset,
                current_response_id=current_response_id,
                seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
                cursor_fingerprint=state.cursor_fingerprint,
                settled_response_id=dedupe.settled_response_id,
                pending_settled_response_id=dedupe.pending_settled_response_id,
                pending_settled_at=dedupe.pending_settled_at,
            )
            await _write_forward_state_async(bridge_dir, updated)
            continue
        # ``/compact`` refusal ("Not enough messages to compact."). Claude
        # fired ``PreCompact`` (raising the spinner) but declined to compact,
        # so no completion signal follows and the spinner is stranded. Defer
        # the dismissal (see ``pending_compaction_dismiss_seq``) — the raising
        # ``PreCompact`` hook can land in the SAME poll and is forwarded AFTER
        # this transcript phase, so dismissing now would clear nothing and
        # leave a fresh spinner. Scope it to the refused compaction's OWN
        # pending seq (already minted by the prescan, since Claude writes
        # ``PreCompact`` before the refusal stdout) so it can never dismiss a
        # later genuine compaction. If no token is pending the ``PreCompact``
        # was missed and no spinner is up — nothing to dismiss. The item still
        # forwards below as a ``slash_command`` bubble carrying the text.
        if item.is_compact_noop:
            refused = _read_compaction_state(bridge_dir).pending
            if refused is not None:
                dedupe.pending_compaction_dismiss_seq = refused.seq
        if skip_user_messages and item.item_type == "message" and item.data.get("role") == "user":
            seen_source_ids.append(item.source_id)
            seen.add(item.source_id)
            continue
        retry_key = f"item:{item.source_id}"
        if retry_tracker.retry_delay_s(retry_key) is not None:
            if batch and not await flush_batch():
                return updated
            retry_tracker.draining = True
            return updated
        if (
            retry_tracker.draining
            and batch_capability is not None
            and batch_capability.supported is not False
            # An item retrying after a failed batch goes on its own, then batching resumes.
            and not retry_tracker.has_retry_state(retry_key)
            and not (item.item_type == "message" and item.data.get("role") == "user")
        ):
            item_bytes = (
                len(_encoded_subagent_batch([_PendingSubagentItem(_capped_for_upload(item))])) - 2
            )
            if item_bytes + 2 <= MAX_SUBAGENT_EVENT_BATCH_BYTES:
                if batch and (
                    len(batch) >= MAX_SESSION_EVENT_BATCH_EVENTS
                    or batch_bytes + 1 + item_bytes > MAX_SUBAGENT_EVENT_BATCH_BYTES
                ):
                    if not await flush_batch():
                        return updated
                batch_bytes += (1 if batch else 0) + item_bytes
                batch.append(item)
                continue
        if batch and not await flush_batch():
            return updated
        if retry_tracker.draining and posted_this_pass:
            # Pace the backlog in this same pass, so cursor, turn and hook order stay as is.
            await _drain_pause(_DRAIN_ITEM_INTERVAL_S)
        try:
            await _post_external_conversation_item(
                client,
                session_id=session_id,
                item=item,
                input_boundaries=dedupe.input_boundaries,
                transcript_root=transcript_root,
            )
        except httpx.HTTPError as exc:
            decision = retry_tracker.record_failure(retry_key, exc, session_id=session_id)
            retry_tracker.draining = True
            if decision.exhausted:
                _logger.error(
                    "Dropping Claude transcript item after %s; "
                    "session=%s source_id=%s item_type=%s "
                    "attempts=%s http_status=%s",
                    _exhausted_cause(decision),
                    session_id,
                    item.source_id,
                    item.item_type,
                    decision.attempts,
                    _http_status_for_log(exc),
                    extra={"session_id": session_id},
                )
                # Dead-letter the dropped item for recovery (#1120; replay #1579).
                append_dead_letter(
                    bridge_dir,
                    session_id=session_id,
                    event_type="external_conversation_item",
                    payload={
                        "item_type": item.item_type,
                        "item_data": item.data,
                        "response_id": item.response_id,
                    },
                    reason=(
                        "permanent HTTP failure after retries"
                        if decision.permanent
                        else "transient HTTP failure after retries"
                    ),
                    # Ambiguous only if the request may have reached the server, as after
                    # a read timeout; an error status or an unsent request isn't.
                    delivered_ambiguous=post_may_have_been_delivered(exc),
                    http_status=_http_status_for_log(exc),
                )
                if _is_session_not_bound(exc):
                    # The session now lives on another runner; a failed status
                    # from this one would fail it there.
                    _log_session_not_bound_once(
                        dedupe, session_id=session_id, source_id=item.source_id
                    )
                else:
                    refused = dedupe.refused_turn_report
                    await _post_forwarder_failed_status(
                        client,
                        session_id=session_id,
                        reason=(
                            f"transcript item {item.source_id} rejected"
                            if decision.permanent
                            else f"transcript item {item.source_id} not delivered after retries"
                        ),
                        source_id=retry_key,
                        http_error=exc,
                        response_id=current_response_id,
                        # An item of a turn whose end was refused reports as that turn's end.
                        report_id=refused[1]
                        if refused is not None and item.source_id in refused[0]
                        else None,
                    )
                seen.add(item.source_id)
                seen_source_ids.append(item.source_id)
                updated = replace(
                    updated,
                    transcript_path=state.transcript_path,
                    line_cursor=state.line_cursor,
                    byte_offset=state.byte_offset,
                    current_response_id=current_response_id,
                    seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
                    cursor_fingerprint=state.cursor_fingerprint,
                    settled_response_id=dedupe.settled_response_id,
                    pending_settled_response_id=dedupe.pending_settled_response_id,
                    pending_settled_at=dedupe.pending_settled_at,
                )
                await _write_forward_state_async(bridge_dir, updated)
                continue
            # Ambiguous transport failures (request sent, no response seen)
            # retry like any other transient failure: the POST carries a
            # ``source_id`` idempotency key and the server dedupes a re-post
            # of an already-committed item, so a retry can never duplicate
            # the bubble — while skipping would silently lose the message
            # from the conversation store whenever the server had NOT
            # committed it.
            _logger.warning(
                "Failed to forward Claude transcript item; session=%s source_id=%s "
                "item_type=%s attempt=%s permanent=%s "
                "next_retry_s=%.3f http_status=%s",
                session_id,
                item.source_id,
                item.item_type,
                decision.attempts,
                decision.permanent,
                decision.delay_s,
                _http_status_for_log(exc),
                exc_info=True,
                extra={"session_id": session_id},
            )
            return updated
        retry_tracker.clear(retry_key)
        posted_this_pass += 1
        await _maybe_sync_effort_from_slash_command(client, session_id=session_id, item=item)
        seen.add(item.source_id)
        seen_source_ids.append(item.source_id)
        updated = replace(
            updated,
            transcript_path=state.transcript_path,
            line_cursor=state.line_cursor,
            byte_offset=state.byte_offset,
            current_response_id=current_response_id,
            seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
            cursor_fingerprint=state.cursor_fingerprint,
            settled_response_id=dedupe.settled_response_id,
            pending_settled_response_id=dedupe.pending_settled_response_id,
            pending_settled_at=dedupe.pending_settled_at,
        )
        await _write_forward_state_async(bridge_dir, updated)
    if batch and not await flush_batch():
        return updated
    # Everything read was posted. Pacing continues while the session wrote more meanwhile.
    if retry_tracker.draining and (
        _transcript_end_offset(state.transcript_path, transcript_root) <= result.byte_offset
    ):
        retry_tracker.draining = False
    feedback_at = result.stop_hook_feedback_at
    if feedback_at is not None:
        # Omnigent's Stop hook runs beside the blocking one, so its edge did not end
        # the turn. The hook phase runs after this one and, if that edge is not
        # forwarded yet, still posts its idle but arms no settle (_is_blocked_stop_edge).
        dedupe.stop_hook_feedback_at = max(
            feedback_at, dedupe.stop_hook_feedback_at or feedback_at
        )
        # Each settle answers its own Stop edge; a later pending one can coexist.
        cancel_pending = (
            dedupe.pending_settled_response_id is not None
            and stop_hook_feedback_cancels(feedback_at, dedupe.pending_settled_at)
        )
        cancel_active = dedupe.settled_response_id is not None and stop_hook_feedback_cancels(
            feedback_at, dedupe.settled_at
        )
        if cancel_pending or cancel_active:
            with contextlib.suppress(Exception):
                _logger.info(
                    "Claude native Stop hook feedback kept the turn open: session=%s "
                    "feedback_at=%s pending=%s pending_stop_at=%s active=%s active_stop_at=%s",
                    session_id,
                    feedback_at,
                    dedupe.pending_settled_response_id if cancel_pending else None,
                    dedupe.pending_settled_at if cancel_pending else None,
                    dedupe.settled_response_id if cancel_active else None,
                    dedupe.settled_at if cancel_active else None,
                    extra={"session_id": session_id},
                )
        if cancel_pending:
            dedupe.pending_settled_response_id = None
            dedupe.pending_settled_at = None
        if cancel_active:
            dedupe.settled_response_id = None
    # Fully-consumed batch: a pending settle may activate now, provided
    # this batch carried no assistant output for the settling turn.
    _promote_pending_settle(
        dedupe,
        items,
        transcript_path=state.transcript_path,
        byte_offset=result.byte_offset,
        transcript_root=transcript_root,
    )
    fingerprint = _jsonl_cursor_fingerprint(
        state.transcript_path, result.byte_offset, transcript_root=transcript_root
    )
    # A worktree move can race the read or POSTs. Keep the last valid cursor
    # if the advanced one cannot be fingerprinted; seen IDs deduplicate replay.
    cursor = (
        state
        if fingerprint is None
        else replace(
            state,
            line_cursor=result.line_cursor,
            byte_offset=result.byte_offset,
            cursor_fingerprint=fingerprint,
        )
    )
    updated = replace(
        updated,
        transcript_path=cursor.transcript_path,
        line_cursor=cursor.line_cursor,
        byte_offset=cursor.byte_offset,
        current_response_id=current_response_id,
        seen_source_ids=_bounded_seen_source_ids(seen_source_ids),
        cursor_fingerprint=cursor.cursor_fingerprint,
        settled_response_id=dedupe.settled_response_id,
        pending_settled_response_id=dedupe.pending_settled_response_id,
        pending_settled_at=dedupe.pending_settled_at,
        settled_at=dedupe.settled_at,
        stop_hook_feedback_at=dedupe.stop_hook_feedback_at,
    )
    await _write_forward_state_async(bridge_dir, updated)
    # POST usage AFTER items so the ring never leads the transcript.
    await _post_context_usage_if_changed(
        client,
        session_id=session_id,
        bridge_dir=bridge_dir,
        dedupe=dedupe,
        latest_usage=result.latest_usage,
    )
    status_state = await asyncio.to_thread(read_claude_context_state, bridge_dir)
    status_model = concrete_reported_model(status_state.get("model")) if status_state else None
    await _post_model_change_if_new(
        client,
        session_id=session_id,
        dedupe=dedupe,
        model=status_model or result.latest_model,
        rate_limit_gate=retry_tracker.rate_limit_gate,
    )
    # Mirror a TUI-side `/rename` to the web session list. Claude writes the
    # operator's title as a `custom-title` metadata record, which renders no
    # conversation item, so this is the only path that surfaces it.
    await _post_title_change_if_new(
        client,
        session_id=session_id,
        dedupe=dedupe,
        title=result.latest_custom_title,
    )
    return updated


async def _post_context_usage_if_changed(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    dedupe: _ForwardDedupeState,
    latest_usage: Mapping[str, int] | None,
) -> None:
    """
    POST the session's context usage when a field the server reads moved since the last post.

    The quiet poll and the post after new items share this check. Claude rewrites the
    gauge while a reply streams, and a rewrite that only moves one model call's output
    tokens changes nothing the server stores, so neither path posts for it.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param dedupe: Last usage / context-window values POSTed; updated on success.
    :param latest_usage: The last complete assistant record's ``message.usage`` read
        this poll, or ``None`` when the poll read no records.
    """
    # Best-effort: a failed post is retried on the next poll.
    #
    # Authoritative source for both numerator and denominator is the
    # statusLine stdin captured by ``omnigent.harnesses.claude_native.status``
    # — Claude Code knows the real context window for the active
    # model + beta tier. The JSONL ``message.usage`` is used as a
    # numerator fallback only when the statusLine hasn't fired yet
    # (e.g. cold-resume before the first render tick).
    status_state = await asyncio.to_thread(read_claude_context_state, bridge_dir)
    context_window_value = (
        status_state.get("context_window_size") if status_state is not None else None
    )
    resolved_context_window = (
        context_window_value if isinstance(context_window_value, int) else None
    )
    usage_from_status = (
        _usage_from_status_state(status_state) if status_state is not None else None
    )
    posted_usage: dict[str, float] | None = usage_from_status
    if posted_usage is None and latest_usage is not None:
        posted_usage = dict(latest_usage)
    # Cost (``cumulative_cost_usd``) is POSTed separately by
    # ``_forward_session_cost``, which reconciles the statusLine total with the
    # forwarder's real-time sub-agent transcript estimate via max(). Strip it
    # here so this token/context-window post and the cost post don't both SET
    # ``total_cost_usd`` with different values and flap it on alternating polls.
    if posted_usage is not None and "cumulative_cost_usd" in posted_usage:
        posted_usage = {
            key: value for key, value in posted_usage.items() if key != "cumulative_cost_usd"
        }
    usage_changed = posted_usage is not None and _server_read_usage(
        posted_usage
    ) != _server_read_usage(dedupe.usage)
    window_changed = (
        resolved_context_window is not None and resolved_context_window != dedupe.context_window
    )
    # OTel token usage is sourced from the transcript, NOT from ``posted_usage``.
    # ``posted_usage`` prefers the statusLine gauge, which is re-read every poll
    # and moves while a message is still streaming, so recording it would emit
    # several spans per API call and a summing backend would multiply-count the
    # same prompt. ``latest_usage`` is the last COMPLETE assistant
    # record's ``message.usage`` — one final figure per API call — and the
    # dedupe keeps each one to a single span, so summing matches what the
    # provider actually charged for.
    token_usage = _gen_ai_usage_tokens(latest_usage)
    record_token_usage = token_usage if token_usage != dedupe.recorded_token_usage else None
    if usage_changed or window_changed:
        try:
            await _post_external_session_usage(
                client,
                session_id=session_id,
                usage=posted_usage,
                context_window=resolved_context_window,
                token_usage=record_token_usage,
            )
            if usage_changed:
                dedupe.usage = posted_usage
            if window_changed:
                dedupe.context_window = resolved_context_window
            if record_token_usage is not None:
                dedupe.recorded_token_usage = record_token_usage
        except httpx.HTTPError as exc:
            _logger.warning(
                "Failed to forward Claude transcript usage; session=%s http_status=%s",
                session_id,
                _http_status_for_log(exc),
                exc_info=True,
                extra={"session_id": session_id},
            )
    elif record_token_usage is not None:
        # A quiet poll already posted this gauge, so there is nothing to send, but the API
        # call's tokens still get their one span.
        _record_claude_token_usage(session_id, record_token_usage)
        dedupe.recorded_token_usage = record_token_usage


# The usage fields the server stores or publishes from an ``external_session_usage`` post
# (``context_window`` is compared on its own). It ignores the rest, such as one model
# call's input and output tokens, so a change to only those is not worth a post.
_SERVER_READ_USAGE_KEYS = frozenset(
    {
        "context_tokens",
        "cumulative_cost_usd",
        "policy_cost_usd",
        "cumulative_input_tokens",
        "cumulative_output_tokens",
        "cumulative_cache_read_input_tokens",
        "cost_complete",
        "model",
        "subagent_costs_usd",
    }
)


def _server_read_usage(usage: Mapping[str, object] | None) -> dict[str, object] | None:
    """
    Keep the fields of a usage post that the server reads.

    :param usage: A posted or about-to-post usage dict, or ``None``.
    :returns: Its :data:`_SERVER_READ_USAGE_KEYS` entries, or ``None`` for ``None``.
    """
    if usage is None:
        return None
    return {key: value for key, value in usage.items() if key in _SERVER_READ_USAGE_KEYS}


def _read_hook_events_for_state(
    bridge_dir: Path,
    state: HookForwardState,
) -> HookReadResult:
    """
    Read hook events using the best cursor available in ``state``.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Current hook forwarder state.
    :returns: Hook records and updated cursors. States without a
        byte offset are migrated by one line-cursor compatibility scan.
    """
    if state.byte_offset is None:
        return read_hook_events_since_with_position(bridge_dir, state.event_cursor)
    return read_hook_events_from_offset(
        bridge_dir,
        state.byte_offset,
        start_event_count=state.event_cursor,
    )


async def _prescan_precompact_edges(
    bridge_dir: Path,
    hook_state: HookForwardState | None,
) -> None:
    """
    Mint pending tokens for newly-visible ``PreCompact`` edges before items.

    Within one poll the transcript forwarder (which processes the
    ``isCompactSummary`` completion record) runs *before* the hook forwarder
    (which mints the ``PreCompact`` token). A ``PreCompact`` and its summary
    that first become visible in the same poll would otherwise lose the
    boundary: the summary is consumed with no token yet minted. This scan
    reads the same hook records WITHOUT advancing the hook cursor and notes
    each ``PreCompact`` via :func:`_note_precompact`, keyed by ``event_cursor``
    so the main hook phase does not re-mint. Only ``PreCompact`` edges are
    touched — message/status/task semantics are untouched and stay owned by
    :func:`_forward_available_status_events`.

    Cost note: this deliberately re-reads the same unforwarded hook records
    that :func:`_forward_available_status_events` reads later in the poll —
    one extra ``hooks.jsonl`` scan per poll that scales with the unforwarded
    backlog. It is correctness-neutral (the ``event_cursor`` idempotency key
    makes the double-mint a no-op) and cheap relative to the network POSTs in
    the same poll; folding the two reads into one shared pass is a possible
    micro-optimisation, deliberately not taken here to keep the prescan a
    self-contained, side-effect-only step that cannot perturb the main
    forwarding order.

    :param bridge_dir: Native Claude bridge directory.
    :param hook_state: Current hook cursor, or ``None`` before it is seeded
        (nothing to prescan yet).
    :returns: None.
    """
    if hook_state is None:
        return
    result = await asyncio.to_thread(_read_hook_events_for_state, bridge_dir, hook_state)
    for record in result.records:
        if record.event_name != "PreCompact":
            continue
        await _note_precompact(
            bridge_dir,
            claude_session_id=record.claude_session_id,
            transcript_path=(
                str(record.transcript_path) if record.transcript_path is not None else None
            ),
            event_cursor=record.event_cursor,
            recorded_at=record.recorded_at,
        )


def _validated_hook_state(
    bridge_dir: Path,
    state: HookForwardState,
    *,
    session_id: str,
) -> HookForwardState:
    """
    Reset a hook cursor if its byte-offset fingerprint is stale.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Hook cursor loaded from memory or disk.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``. Used for diagnostics.
    :returns: ``state`` when its byte cursor still matches the file,
        otherwise a fresh cursor at the beginning of ``hooks.jsonl``.
    """
    if state.byte_offset is None:
        return state
    hooks_path = bridge_dir / _HOOKS_FILE
    current_fingerprint = _jsonl_cursor_fingerprint(hooks_path, state.byte_offset)
    if current_fingerprint is None:
        _logger.warning(
            "Claude hook JSONL cursor invalid; resetting cursor; session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    elif state.cursor_fingerprint is None:
        _logger.warning(
            "Claude hook JSONL cursor missing fingerprint; resetting cursor; "
            "session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    elif current_fingerprint == state.cursor_fingerprint:
        return state
    else:
        _logger.warning(
            "Claude hook JSONL cursor fingerprint changed; resetting cursor; "
            "session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    return HookForwardState(
        event_cursor=0,
        byte_offset=0,
        cursor_fingerprint=_jsonl_cursor_fingerprint(hooks_path, 0),
    )


def _read_transcript_items_for_state(
    state: TranscriptForwardState,
    agent_name: str,
    settled_response_id: str | None = None,
    pending_settled_response_id: str | None = None,
    pending_settled_at: float | None = None,
    end_offset: int | None = None,
    transcript_root: Path | None = None,
) -> TranscriptReadResult:
    """
    Read transcript items using the best cursor available in ``state``.

    :param state: Current transcript forwarder state.
    :param agent_name: Agent/model name to stamp on mirrored output.
    :param settled_response_id: Active turn-settle latch — assistant
        output inheriting this id parses as a scheduled wake.
    :param pending_settled_response_id: Stopped turn awaiting transcript
        quiescence; peer inputs can already establish a new turn.
    :param pending_settled_at: Timestamp of the pending Stop edge.
    :param end_offset: Byte offset the read stops at, so the items match the
        snapshot a caller already inspected. ``None`` reads to the end.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: Transcript items and updated cursors. States without a
        byte offset are migrated by one line-cursor compatibility scan.
    """
    if state.byte_offset is None:
        return read_transcript_items_since_with_position(
            state.transcript_path,
            state.line_cursor,
            agent_name=agent_name,
            current_response_id=state.current_response_id,
            settled_response_id=settled_response_id,
            pending_settled_response_id=pending_settled_response_id,
            pending_settled_at=pending_settled_at,
            settled_at=state.settled_at,
            transcript_root=transcript_root,
        )
    return read_transcript_items_from_offset(
        state.transcript_path,
        state.byte_offset,
        start_line=state.line_cursor,
        agent_name=agent_name,
        current_response_id=state.current_response_id,
        settled_response_id=settled_response_id,
        pending_settled_response_id=pending_settled_response_id,
        pending_settled_at=pending_settled_at,
        settled_at=state.settled_at,
        byte_limit=None if end_offset is None else max(0, end_offset - state.byte_offset),
        transcript_root=transcript_root,
    )


def _validated_transcript_state(
    state: TranscriptForwardState,
    *,
    session_id: str,
    transcript_root: Path | None = None,
) -> TranscriptForwardState:
    """
    Reset a transcript cursor if its byte-offset fingerprint is stale.

    :param state: Transcript cursor loaded from memory or disk.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``. Used for diagnostics.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: ``state`` unchanged when its byte cursor still matches
        the file; ``state`` with an adopted fingerprint (no reset)
        when the cursor is at byte 0 / line 0 and the file just
        appeared; otherwise a cursor skipped to end-of-file with
        ``seen_source_ids`` preserved so already-forwarded items
        are not re-posted.
    """
    if state.byte_offset is None:
        return state
    current_fingerprint = _jsonl_cursor_fingerprint(
        state.transcript_path, state.byte_offset, transcript_root=transcript_root
    )
    if current_fingerprint is None:
        if not state.transcript_path.exists():
            return state
        _logger.warning(
            "Claude transcript cursor invalid; skipping to end of transcript; "
            "session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    elif state.cursor_fingerprint is None:
        if state.byte_offset == 0 and state.line_cursor == 0:
            # State was written before the transcript file existed (fingerprint
            # was None because the file was missing). The file now exists and
            # the cursor is still at the start — adopt the computed fingerprint
            # without resetting seen_source_ids.
            return replace(
                state,
                cursor_fingerprint=current_fingerprint,
            )
        _logger.warning(
            "Claude transcript cursor missing fingerprint; skipping to end of transcript; "
            "session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    elif current_fingerprint == state.cursor_fingerprint:
        return state
    else:
        _logger.warning(
            "Claude transcript cursor fingerprint changed; skipping to end of transcript; "
            "session=%s byte_offset=%s",
            session_id,
            state.byte_offset,
            extra={"session_id": session_id},
        )
    end_offset = _transcript_end_offset(state.transcript_path, transcript_root)
    return TranscriptForwardState(
        transcript_path=state.transcript_path,
        line_cursor=0,
        byte_offset=end_offset,
        cursor_fingerprint=_jsonl_cursor_fingerprint(
            state.transcript_path, end_offset, transcript_root=transcript_root
        ),
        seen_source_ids=state.seen_source_ids,
    )


async def _post_external_conversation_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    item: ClaudeTranscriptItem,
    input_boundaries: ClaudeInputBoundaries | None = None,
    transcript_root: Path | None = None,
) -> None:
    """
    Post one mirrored transcript item to the Sessions API.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param item: Transcript-derived conversation item.
    :param transcript_root: The session's trusted transcript root when sandboxed; the
        boundary reads confine to it, ``None`` when unsandboxed.
    :returns: None.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    from omnigent.runtime import telemetry

    _log_transcript_failure(session_id, item)
    item_data = item.data
    receipt = None
    if (
        armed(session_id)
        and input_boundaries is not None
        and item.transcript_path is not None
        and item.transcript_offset is not None
        and item.item_type == "message"
        and item.data.get("role") == "user"
    ):
        receipt = await asyncio.to_thread(
            input_boundaries.receipt,
            item.transcript_path,
            item.transcript_offset,
            transcript_root,
        )
        observe(session_id, "claude_receipt", {**receipt, "source_id": item.source_id})
    # The server caps output after body validation; cap the mirror before upload
    # so a large tool result can reach that handler. The native transcript stays full.
    if item.item_type == "function_call_output" and isinstance(
        output := item_data.get("output"), str
    ):
        item_data = {**item_data, "output": cap_tool_output(output)}

    # The forwarder is the decoupled response path (it tails Claude's
    # transcript and re-POSTs items under its own trace, not the request's).
    # session_scope binds the session generically (the processor stamps
    # session.id on this span and any other span in the forward); response_id
    # is per-item, so it's set explicitly.
    with (
        telemetry.session_scope(session_id),
        telemetry.span(
            "claude_native.forward",
            attributes={"omnigent.response_id": item.response_id},
        ),
    ):
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": item.item_type,
                    "item_data": item_data,
                    "response_id": item.response_id,
                    # Server-side idempotency key: the forwarder retries a
                    # timed-out POST it cannot know the disposition of, so
                    # the server derives the item's id from this and treats
                    # a re-post as a no-op instead of a duplicate.
                    "source_id": item.source_id,
                    **(
                        {"subagent_return_id": item.subagent_return_id}
                        if item.subagent_return_id is not None
                        else {}
                    ),
                    **({"agent_message_candidate": True} if item.agent_message_candidate else {}),
                },
            },
        )
        resp.raise_for_status()

    if (
        receipt is not None
        and input_boundaries is not None
        and item.transcript_path is not None
        and item.transcript_offset is not None
    ):
        await asyncio.to_thread(
            input_boundaries.acknowledge,
            item.transcript_path,
            item.transcript_offset,
            transcript_root,
        )


async def _post_external_output_text_delta(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    delta: ClaudeMessageDelta,
) -> None:
    """
    Post one streamed assistant-text chunk to the Sessions API.

    Published as a transient ``response.output_text.delta`` SSE event
    (no persistence). ``message_id``/``index``/``final`` let the web UI
    scope an in-flight buffer per message, order chunks, and know when
    the live stream for a message ends; the authoritative final text
    still arrives separately via ``external_conversation_item``.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param delta: Parsed streamed chunk.
    :returns: None.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json=_delta_event(delta),
    )
    resp.raise_for_status()


def _delta_event(delta: ClaudeMessageDelta) -> dict[str, object]:
    return {
        "type": "external_output_text_delta",
        "data": {
            "delta": delta.delta,
            "message_id": delta.message_id,
            "index": delta.index,
            "final": delta.final,
        },
    }


async def _post_delta_batch(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    deltas: list[ClaudeMessageDelta],
    batch_capability: _SessionEventBatchCapability,
) -> bool:
    """Post *deltas*; return whether the server accepted any of them."""

    async def post_individually() -> bool:
        delivered = False
        for delta in deltas:
            try:
                await _post_external_output_text_delta(client, session_id=session_id, delta=delta)
                delivered = True
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    raise  # rate limited: the caller drops the rest and holds back later posts
                _logger.debug(
                    "Dropping Claude streamed delta after HTTP failure; session=%s "
                    "message_id=%s index=%s http_status=%s",
                    session_id,
                    delta.message_id,
                    delta.index,
                    _http_status_for_log(exc),
                    extra={"session_id": session_id},
                )
        return delivered

    if len(deltas) == 1 or batch_capability.supported is False:
        return await post_individually()
    events = [_delta_event(delta) for delta in deltas]
    try:
        response = await client.post(f"/v1/sessions/{session_id}/events", json=events)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 422:
            raise
        # Servers predating event arrays reject a list before applying entries.
        batch_capability.supported = False
        return await post_individually()
    batch_capability.supported = True
    return True


async def _forward_available_deltas(
    *,
    client: httpx.AsyncClient,
    session_id: str,
    bridge_dir: Path,
    state: DeltaForwardState,
    seen_keys: dict[tuple[str, int], None],
    batch_capability: _SessionEventBatchCapability | None = None,
    rate_limit_gate: RateLimitGate | None = None,
) -> DeltaForwardState:
    """
    Forward newly appended assistant-text deltas to the active session.

    Reads complete records appended to ``message_deltas.jsonl`` after
    the current byte offset and publishes each as a transient
    ``external_output_text_delta``. Deltas are best-effort live preview:
    a per-chunk POST failure is logged and dropped (the authoritative
    final message still arrives via ``external_conversation_item``)
    rather than retried, so a transient blip can never wedge the tail.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id deltas are forwarded
        to — the currently active session, so chunks streamed after a
        ``/clear`` land on the rotated session.
    :param bridge_dir: Native Claude bridge directory.
    :param state: Current delta cursor state.
    :param seen_keys: In-memory ``(message_id, index)`` dedupe ring,
        mutated in place. Guards the rare file-truncation rewind where
        the reader restarts from offset ``0``.
    :param rate_limit_gate: The session's shared rate-limit gate; while it is
        closed, previews are dropped instead of posted.
    :returns: The updated delta cursor state (offset advanced past the
        records just read).
    """
    # The deltas file only exists once the MessageDisplay hook has fired
    # for this Claude process. Skip the worker-thread read until then so
    # idle / non-streaming polls don't churn the thread pool (this loop
    # polls every ~0.25s). A bare ``exists()`` is a cheap stat consistent
    # with the other sync reads this loop already does each poll.
    if not (bridge_dir / MESSAGE_DELTAS_FILE).exists():
        return state
    result = await asyncio.to_thread(
        read_message_deltas_from_offset, bridge_dir, state.byte_offset
    )
    if result.byte_offset == state.byte_offset and not result.deltas:
        return state
    if batch_capability is None:
        batch_capability = _SessionEventBatchCapability()
    pending: list[ClaudeMessageDelta] = []
    pending_bytes = 2  # JSON array brackets

    async def flush() -> None:
        nonlocal pending, pending_bytes
        if not pending:
            return
        if rate_limit_gate is not None and rate_limit_gate.remaining_s() > 0:
            # Previews are transient and the final items carry the text, so a
            # rate-limited session drops them instead of posting them.
            pending = []
            pending_bytes = 2
            return
        try:
            delivered = await _post_delta_batch(
                client,
                session_id=session_id,
                deltas=pending,
                batch_capability=batch_capability,
            )
            # Only a delta the server took ends a rate limit; a swallowed 503 doesn't.
            if delivered:
                _note_confirmed_delivery()
                if rate_limit_gate is not None:
                    rate_limit_gate.reset()
            else:
                _note_forwarding_interrupted()
        except httpx.HTTPError as exc:
            _note_forwarding_interrupted()
            _record_rate_limit(rate_limit_gate, exc)
            _logger.debug(
                "Dropping %d Claude streamed deltas after HTTP failure; session=%s http_status=%s",
                len(pending),
                session_id,
                _http_status_for_log(exc),
                extra={"session_id": session_id},
            )
        pending = []
        pending_bytes = 2

    for delta in result.deltas:
        key = (delta.message_id, delta.index)
        if key in seen_keys:
            continue
        seen_keys[key] = None
        while len(seen_keys) > _MAX_SEEN_DELTA_KEYS:
            del seen_keys[next(iter(seen_keys))]
        event_bytes = len(encode_session_event_batch([_delta_event(delta)])) - 2
        if pending and (
            len(pending) >= _MAX_DELTA_BATCH_EVENTS
            or pending_bytes + 1 + event_bytes > _MAX_DELTA_BATCH_BYTES
        ):
            await flush()
        pending.append(delta)
        pending_bytes += event_bytes + (1 if len(pending) > 1 else 0)
        if pending_bytes >= _MAX_DELTA_BATCH_BYTES:
            await flush()
    await flush()
    updated = DeltaForwardState(byte_offset=result.byte_offset)
    await _write_delta_forward_state_async(bridge_dir, updated)
    return updated


async def _post_external_session_usage(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    usage: Mapping[str, object] | None,
    context_window: int | None = None,
    token_usage: dict[str, int] | None = None,
) -> None:
    """
    Post one ``external_session_usage`` event to the Sessions API.

    At least one of ``usage`` / ``context_window`` must be set; a
    payload with neither is a no-op (the server would 400 it).

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param usage: ``message.usage`` snapshot, or ``None`` to skip. Values are
        numeric counters/costs, plus an optional ``model`` string tagging the
        cost with the active model for per-model attribution.
    :param context_window: Resolved window in tokens, or ``None`` to
        leave the server's persisted value untouched.
    :param token_usage: One API call's final token counters to record on the
        span as ``gen_ai.usage.*``, e.g. ``{"input_tokens": 1523,
        "output_tokens": 847}``. ``None`` records no token attributes. Pass
        only counts not already recorded — a backend that sums usage across
        spans double-counts a repeated figure.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    payload: dict[str, object] = {}
    if usage is not None:
        payload.update(usage)
    if context_window is not None:
        payload["context_window"] = context_window
    if not payload:
        return
    from omnigent.runtime import telemetry

    # A native Claude turn runs to completion in the terminal, so the
    # harness executor's TurnComplete carries no usage and the agent span
    # closes without any ``gen_ai.usage.*``. This forwarder is the only
    # place that sees the real token counts, so stamp them here — under
    # session_scope, which is what makes per-session token totals queryable
    # in MLflow / any OTel backend.
    with (
        telemetry.session_scope(session_id),
        telemetry.span("claude_native.usage") as usage_span,
    ):
        if token_usage is not None:
            telemetry.record_llm_usage(usage_span, token_usage)
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_session_usage", "data": payload},
        )
        resp.raise_for_status()


def _record_claude_token_usage(session_id: str, token_usage: dict[str, int]) -> None:
    """
    Record one API call's token counters on a ``claude_native.usage`` span without a post.

    :param session_id: Omnigent session/conversation id.
    :param token_usage: Token counters, e.g. ``{"input_tokens": 1523, "output_tokens": 847}``.
    """
    from omnigent.runtime import telemetry

    with (
        telemetry.session_scope(session_id),
        telemetry.span("claude_native.usage") as usage_span,
    ):
        telemetry.record_llm_usage(usage_span, token_usage)


# Usage keys that carry token counts, in the spelling ``record_llm_usage``
# expects. ``context_tokens`` is deliberately absent: it is a derived
# input+cache total for the context-window gauge, not a GenAI usage counter.
_GEN_AI_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _gen_ai_usage_tokens(usage: Mapping[str, float | str] | None) -> dict[str, int] | None:
    """
    Extract the token counters from a usage payload for OTel recording.

    Non-token entries (``context_tokens``, cost floats, the ``model``
    tag) are dropped, so a cost-only post records no token attributes
    rather than inventing zeros.

    :param usage: Usage payload posted to the Sessions API, or ``None``.
    :returns: Token counts keyed for
        :func:`omnigent.runtime.telemetry.record_llm_usage`, e.g.
        ``{"input_tokens": 1523, "output_tokens": 847}``. ``None`` when the
        payload carries no input/output counts.
    """
    if usage is None:
        return None
    tokens = {
        key: int(value)
        for key, value in usage.items()
        if key in _GEN_AI_TOKEN_KEYS and isinstance(value, (int, float))
    }
    if "input_tokens" not in tokens and "output_tokens" not in tokens:
        return None
    return tokens


async def _post_external_permission_mode_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    mode: str,
    initial_observation: bool,
) -> None:
    """
    Post one ``external_permission_mode_change`` event to the Sessions API.

    Lets the web mode picker reflect a shift+tab switch made inside the Claude
    Code terminal, which Omnigent has no other way to observe.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    :param mode: Permission mode the pane now shows, e.g. ``"auto"``.
    :param initial_observation: Whether this reports startup rather than an observed switch.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_permission_mode_change",
            "data": {"permission_mode": mode, "initial_observation": initial_observation},
        },
    )
    resp.raise_for_status()


def _read_pane_observation(
    bridge_dir: Path, *, session_id: str
) -> tuple[PaneSignals, HookForwardState | None]:
    """Capture the pane, deferring retry handling if parent ownership has not been forwarded."""
    checkpoint = _read_hook_state(bridge_dir)
    if checkpoint is None:
        checkpoint = HookForwardState(event_cursor=0, byte_offset=0)
    else:
        checkpoint = _validated_hook_state(bridge_dir, checkpoint, session_id=session_id)
    signals = read_pane_signals(bridge_dir)
    hooks = _read_hook_events_for_state(bridge_dir, checkpoint)
    if _has_parent_turn_transition(bridge_dir, hooks.records):
        return signals, None
    return signals, checkpoint


async def _forward_pane_signals(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    dedupe: _ForwardDedupeState,
    response_id: str | None = None,
    rate_limit_gate: RateLimitGate | None = None,
) -> None:
    """
    Share one throttled Claude pane capture across the pane-signal relays.

    Neither the permission mode nor a ``/btw`` side-chat is observable to
    Omnigent through the transcript, deltas, or hooks — both live only in the
    rendered pane. Rather than each spawning its own ``tmux capture-pane``
    subprocess, this reads the pane a single time (throttled to
    :data:`_PANE_POLL_INTERVAL_S`) and hands the one snapshot to each relay,
    so the always-on cost is one subprocess per window regardless of how many
    signals are parsed. Rejected retries are recaptured before reporting and interruption.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    :param response_id: Active turn's response id, or ``None`` when unknown.
    :param rate_limit_gate: The session's shared rate-limit gate, passed to the
        permission-mode relay.
    """
    now = time.monotonic()
    if now < dedupe.pane_next_read:
        return
    dedupe.pane_next_read = now + _PANE_POLL_INTERVAL_S
    signals, observed_hooks = await asyncio.to_thread(
        _read_pane_observation, bridge_dir, session_id=session_id
    )
    await _relay_permission_mode(
        client,
        session_id=session_id,
        mode=signals.permission_mode,
        dedupe=dedupe,
        decision_dialog=signals.decision_dialog,
        rate_limit_gate=rate_limit_gate,
    )
    await _relay_btw_overlay(
        client, session_id=session_id, overlay=signals.btw_overlay, dedupe=dedupe
    )
    if observed_hooks is not None:
        await _stop_rejected_api_retry(
            client,
            session_id=session_id,
            bridge_dir=bridge_dir,
            retry=signals.api_retry,
            observed_hooks=observed_hooks,
            response_id=response_id,
            dedupe=dedupe,
        )


async def _stop_rejected_api_retry(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    retry: ApiRetry | None,
    observed_hooks: HookForwardState,
    response_id: str | None,
    dedupe: _ForwardDedupeState,
) -> None:
    """
    Fail the turn and interrupt Claude Code while it retries a rejected request.

    Claude Code reports a retry only in its pane, and fires ``StopFailure``
    after its last attempt, minutes later. The ``failed`` status is posted
    before the Escape so the interrupt's trailing idle cannot settle the turn
    first. A failed post or keystroke is retried on the next capture.
    The pane and parent hooks are rechecked after earlier relays and after
    reporting, before each side effect.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param retry: The retry row parsed from the pane, or ``None``.
    :param observed_hooks: Durable hook checkpoint observed before the pane capture.
    :param response_id: Active turn's response id, or ``None`` when unknown.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    """
    # A prompt sent soon after an interrupt can retry before any capture shows no row.
    if retry is None or dedupe.api_retry_prompt_cursor != dedupe.prompt_submit_cursor:
        dedupe.api_retry_reported = False
        dedupe.api_retry_interrupted = False
        dedupe.api_retry_prompt_cursor = dedupe.prompt_submit_cursor
        dedupe.api_retry_observed_hooks = None
    if retry is None:
        return
    if retry.status not in _REJECTED_API_RETRY_STATUSES or dedupe.api_retry_interrupted:
        return
    if dedupe.api_retry_observed_hooks is None:
        dedupe.api_retry_observed_hooks = observed_hooks
    if not dedupe.api_retry_reported:
        if not await asyncio.to_thread(
            _api_retry_is_current,
            bridge_dir,
            retry=retry,
            observed_hooks=dedupe.api_retry_observed_hooks,
        ):
            return
        detail = _display_text(
            f"API Error: {retry.error}\n\nOmnigent stopped Claude Code from retrying this "
            f"rejected request (attempt {retry.attempt} of {retry.max_retries}).",
            is_api_error=True,
        )
        failure_id = native_failure_id(
            "claude_api_retry", session_id, dedupe.api_retry_prompt_cursor, response_id
        )
        dedupe.api_retry_report_id = failure_id
        try:
            await post_external_session_status(
                client,
                session_id=session_id,
                status="failed",
                response_id=response_id,
                failure_detail=detail,
                # Until it lands, this report is posted again on each poll, with this id.
                report_id=failure_id,
                failure_context={
                    "failure_id": failure_id,
                    "failure_source": "claude_api_retry",
                    "native_harness": "claude-native",
                    "detail_source": "pane_retry_status",
                    "failure_decision": "session_failed",
                    "http_status": retry.status,
                    "native_error_message": retry.error,
                    "runner_version": VERSION,
                },
            )
        except httpx.HTTPError:
            _logger.warning(
                "Failed to report Claude Code's rejected API retry; session=%s status=%s",
                session_id,
                retry.status,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return
        dedupe.api_retry_reported = True
    try:
        dedupe.api_retry_interrupted = await asyncio.to_thread(
            _interrupt_api_retry_if_current,
            bridge_dir,
            retry=retry,
            observed_hooks=dedupe.api_retry_observed_hooks,
        )
    except RuntimeError:
        _logger.warning(
            "Failed to interrupt Claude Code's rejected API retry; session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return


def _api_retry_is_current(
    bridge_dir: Path, *, retry: ApiRetry, observed_hooks: HookForwardState
) -> bool:
    """Recheck the pane and on-disk turn hooks before reporting or interrupting a retry."""
    if read_pane_signals(bridge_dir).api_retry != retry:
        return False
    if (
        observed_hooks.byte_offset
        and observed_hooks.cursor_fingerprint
        != _jsonl_cursor_fingerprint(bridge_dir / _HOOKS_FILE, observed_hooks.byte_offset)
    ):
        return False
    hooks = _read_hook_events_for_state(bridge_dir, observed_hooks)
    return not _has_parent_turn_transition(bridge_dir, hooks.records)


def _interrupt_api_retry_if_current(
    bridge_dir: Path, *, retry: ApiRetry, observed_hooks: HookForwardState
) -> bool:
    """Revalidate ownership immediately before sending Escape."""
    if not _api_retry_is_current(bridge_dir, retry=retry, observed_hooks=observed_hooks):
        return False
    inject_interrupt(bridge_dir, timeout_s=1.0)
    return True


def _has_parent_turn_transition(bridge_dir: Path, records: Sequence[ClaudeHookRecord]) -> bool:
    """Detect parent ownership changes while allowing same-turn compaction and child hooks."""
    parent_ids = read_seen_claude_session_ids(bridge_dir)
    return any(
        (
            record.event_name in {"UserPromptSubmit", "Stop", "StopFailure"}
            or (record.event_name == "SessionStart" and record.source != "compact")
        )
        and not _is_subagent_hook_record(record, parent_claude_session_ids=parent_ids)
        for record in records
    )


async def _relay_permission_mode(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    mode: str | None,
    dedupe: _ForwardDedupeState,
    decision_dialog: bool = False,
    rate_limit_gate: RateLimitGate | None = None,
) -> None:
    """
    Mirror the pane's permission-mode footer to the session label.

    A shift+tab pressed inside the TUI produces no event Omnigent can see, so
    without this the web picker shows a stale mode until the next UI-driven
    switch. The launch mode is posted too, not just later switches: a session
    started in manual mode carries no ``--permission-mode`` arg and no mode
    label, so with nothing posted the web picker has no mode to render and
    hides itself. Best-effort and idempotent. An unreadable footer is reported
    as ``unknown`` once it stays unreadable for several polls, and a failed POST
    is retried next poll. A mode the server rejects as unsupported is retried
    only after a pause, or as soon as the footer changes.

    Only a change between readable observations establishes a selection.
    A switch before the first readable footer is indistinguishable from a
    settings-derived startup mode and remains a passive observation.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param mode: The permission-mode footer parsed from the pane, or ``None``.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    :param decision_dialog: Whether a decision dialog hides the footer. The
        footer returns when the dialog closes, so a wait for the user's answer
        does not count toward unknown.
    :param rate_limit_gate: The session's shared rate-limit gate; while it is closed
        the report waits for a later poll.
    """
    unreadable = mode is None
    if unreadable and decision_dialog:
        return
    if unreadable:
        dedupe.unreadable_permission_mode_polls += 1
        if dedupe.unreadable_permission_mode_polls < _UNREADABLE_PERMISSION_MODE_POLLS:
            return
        mode = "unknown"
    else:
        dedupe.unreadable_permission_mode_polls = 0
        if dedupe.observed_permission_mode is not None and mode != dedupe.observed_permission_mode:
            dedupe.permission_mode_change_pending = True
        dedupe.observed_permission_mode = mode
        if dedupe.rejected_permission_mode != mode:
            dedupe.rejected_permission_mode = None
    if mode == dedupe.rejected_permission_mode:
        if time.monotonic() < dedupe.rejected_permission_mode_retry_at:
            return
        dedupe.rejected_permission_mode = None
    if mode == dedupe.posted_permission_mode and (
        unreadable or not dedupe.permission_mode_change_pending
    ):
        return
    if rate_limit_gate is not None and rate_limit_gate.remaining_s() > 0:
        return
    try:
        await _post_external_permission_mode_change(
            client,
            session_id=session_id,
            mode=mode or "unknown",
            initial_observation=unreadable or not dedupe.permission_mode_change_pending,
        )
    except httpx.HTTPError as exc:
        _record_rate_limit(rate_limit_gate, exc)
        if (
            isinstance(exc, httpx.HTTPStatusError)
            and exc.response.status_code in _UNSUPPORTED_PERMISSION_MODE_STATUSES
        ):
            dedupe.rejected_permission_mode = mode
            dedupe.rejected_permission_mode_retry_at = (
                time.monotonic() + _REJECTED_PERMISSION_MODE_RETRY_S
            )
            _logger.warning(
                "external_permission_mode_change rejected by the server (HTTP %s: %s); "
                "session=%s mode=%s — retrying in %.0fs or when the footer changes",
                exc.response.status_code,
                exc.response.text[:200],
                session_id,
                mode,
                _REJECTED_PERMISSION_MODE_RETRY_S,
                extra={"session_id": session_id},
            )
            return
        _logger.debug(
            "external_permission_mode_change post failed; session=%s mode=%s",
            session_id,
            mode,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    dedupe.posted_permission_mode = mode
    if rate_limit_gate is not None:
        rate_limit_gate.reset()
    if not unreadable:
        dedupe.permission_mode_change_pending = False


async def _relay_btw_overlay(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    overlay: BtwOverlay | None,
    dedupe: _ForwardDedupeState,
) -> None:
    """
    Mirror a completed Claude Code ``/btw`` side-chat into the web view.

    ``/btw`` answers live only in the in-TUI overlay — never in the
    transcript, the message-deltas file, or a hook — so the transcript
    forwarder relays nothing. Given the settled overlay scraped from the
    shared pane capture, this posts it as a single TRANSIENT
    ``external_btw_sidechat`` event: the web UI shows the ephemeral overlay
    (dismissed with Escape) and nothing is written to the main transcript,
    faithful to ``/btw``'s side-chat nature. Both entry points are covered:
    a ``/btw`` typed in the web composer or directly in the embedded terminal.

    Best-effort: a long answer the pane clipped is relayed with the
    ``truncated`` flag set (the overlay points at the terminal for the full
    text — read-only capture cannot page the overlay). Deduped so the
    persistent, history-stacking overlay posts each distinct exchange once;
    a failed POST simply retries next poll.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param overlay: The settled ``/btw`` overlay parsed from the pane, or
        ``None`` when none is shown.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    """
    if overlay is None:
        dedupe.btw_pending_key = None
        return
    key = hashlib.sha256(f"{overlay.question or ''}\x00{overlay.answer}".encode()).hexdigest()
    if key in dedupe.posted_btw_keys:
        return
    # Require the same exchange on two consecutive reads before relaying so a
    # torn capture (footer read, answer still painting) can't post a partial.
    if dedupe.btw_pending_key != key:
        dedupe.btw_pending_key = key
        return
    try:
        await _post_external_btw_sidechat(
            client,
            session_id=session_id,
            question=overlay.question or "/btw",
            answer=overlay.answer,
            truncated=overlay.truncated,
        )
    except httpx.HTTPError:
        # Leave the exchange un-relayed (not in ``posted_btw_keys``) so the
        # next poll retries; the overlay persists until dismissed.
        _logger.debug(
            "claude-native /btw relay post failed; session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    dedupe.posted_btw_keys[key] = None
    dedupe.btw_pending_key = None
    while len(dedupe.posted_btw_keys) > _MAX_SEEN_BTW_KEYS:
        dedupe.posted_btw_keys.pop(next(iter(dedupe.posted_btw_keys)))


async def _post_external_btw_sidechat(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    question: str,
    answer: str,
    truncated: bool,
) -> None:
    """
    Post one transient ``external_btw_sidechat`` event to the Sessions API.

    The server broadcasts it to the conversation's live stream without
    persisting anything (see ``_publish_btw_sidechat``), so the ``/btw``
    exchange shows as a dismissable overlay and never enters the transcript.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param question: The ``/btw`` request line as typed.
    :param answer: The side-chat answer text.
    :param truncated: True when the pane clipped a longer answer.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_btw_sidechat",
            "data": {"question": question, "answer": answer, "truncated": truncated},
        },
    )
    resp.raise_for_status()


async def _post_external_model_change(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    model: str,
) -> None:
    """
    Post one ``external_model_change`` event to the Sessions API.

    Reports the model the pane is actually on — the launch's own model
    included — so every surface renders the harness's truth.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param model: The harness's VERBATIM model, e.g.
        ``"claude-opus-4-8[1m]"`` — never collapsed to a picker alias
        (a family word claims a generation the pane may not be on).
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_model_change", "data": {"model": model}},
    )
    resp.raise_for_status()


async def _post_external_session_title(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    title: str,
) -> None:
    """
    Post one ``external_session_title`` event to the Sessions API.

    Mirrors a ``/rename`` typed in the Claude Code pane onto the Omnigent
    session title so the web session list stops showing the stale
    auto-generated one.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param title: Operator-chosen title, e.g. ``"auth-refactor"``.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_session_title", "data": {"title": title}},
    )
    resp.raise_for_status()


async def _post_title_change_if_new(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    dedupe: _ForwardDedupeState,
    title: str | None,
) -> None:
    """
    Mirror an observed ``/rename`` title to the session, deduped.

    Unlike :func:`_post_model_change_if_new`, the FIRST observation is
    posted rather than used to seed the baseline silently: a
    ``custom-title`` record exists only because the operator ran
    ``/rename``, so there is no passive spawn default to protect.

    A steady-state poll reads only records past its byte cursor, so the
    dedupe is not for the ordinary case — it covers the cursor rewind /
    restart path that re-reads an already-posted record, and it is what
    makes the retry below safe to attempt on every poll.

    Best-effort: a failed POST leaves ``posted_title`` behind
    ``observed_title`` so the next poll retries. ``observed_title`` is
    sticky for exactly this reason — the retry must survive polls whose
    own window carries no rename.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    :param title: Title just observed, or ``None`` when this poll's
        window carried no ``custom-title`` record. ``observed_title`` is
        sticky, so ``None`` does not clear it — a previously-observed but
        unposted title is still retried here.
    """
    if title is not None:
        dedupe.observed_title = title
    if dedupe.observed_title is None or dedupe.observed_title == dedupe.posted_title:
        return
    try:
        await _post_external_session_title(
            client,
            session_id=session_id,
            title=dedupe.observed_title,
        )
        dedupe.posted_title = dedupe.observed_title
    except httpx.HTTPError:
        # Leave posted_title behind observed_title so the next poll retries.
        _logger.warning(
            "Failed to mirror /rename to Omnigent session=%s; the web session "
            "list may show a stale title until the next poll",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _record_rate_limit(gate: RateLimitGate | None, exc: httpx.HTTPError) -> None:
    """Close *gate* for a 429 that a post outside the retry trackers received."""
    if (
        gate is not None
        and isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == 429
    ):
        gate.record_rate_limit(exc.response)


async def _post_model_change_if_new(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    dedupe: _ForwardDedupeState,
    model: str | None,
    rate_limit_gate: RateLimitGate | None = None,
) -> None:
    """
    Report the observed model to ``reported_model``, verbatim and deduped.

    Shared by the transcript-driven path (:func:`_forward_available_items`)
    and the statusLine-driven per-poll path
    (:func:`_forward_model_from_status`). EVERY observation posts — the
    first one is the launch report that seeds the session's
    ``reported_model``, so surfaces show the pane's truth within seconds
    of spawn; the server dedupes by equality, so a steady model costs one
    POST total. Both callers pass the same ``dedupe`` so whichever
    observes a change first posts it and the other no-ops. Best-effort: a
    failed POST leaves ``posted_model`` behind ``observed_model`` so the
    next poll retries.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param dedupe: Shared per-session dedupe state; mutated in place.
    :param model: The harness's verbatim model just observed (e.g.
        ``"claude-opus-4-8[1m]"``), or ``None`` when this source carried
        no model on this poll. ``observed_model`` is sticky across
        polls, so passing ``None`` does NOT clear it — it just means "no
        fresh observation," and a previously-observed-but-unposted model
        is still reconciled (retried) here.
    :param rate_limit_gate: The session's shared rate-limit gate; while it is closed
        the change waits for a later poll.
    """
    model = concrete_reported_model(model)
    if model is not None:
        dedupe.observed_model = model
    if dedupe.observed_model is None or dedupe.observed_model == dedupe.posted_model:
        return
    if rate_limit_gate is not None and rate_limit_gate.remaining_s() > 0:
        return
    try:
        await _post_external_model_change(
            client,
            session_id=session_id,
            model=dedupe.observed_model,
        )
        dedupe.posted_model = dedupe.observed_model
        _note_confirmed_delivery()
        if rate_limit_gate is not None:
            rate_limit_gate.reset()
    except httpx.HTTPError as exc:
        _note_forwarding_interrupted()
        _record_rate_limit(rate_limit_gate, exc)
        # Leave posted_model behind observed_model so the next poll retries.
        _logger.warning(
            "Failed to mirror model change to Omnigent session=%s; model pill / "
            "cost-budget gate may lag until the next poll",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _forward_model_from_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    dedupe: _ForwardDedupeState,
    rate_limit_gate: RateLimitGate | None = None,
) -> None:
    """
    Report the statusLine's active model to ``reported_model`` each poll.

    Claude Code rewrites the statusLine stdin on every TUI render — including
    right after an in-pane ``/model`` switch, BEFORE the next turn runs. The
    wrapper (:mod:`omnigent.harnesses.claude_native.status`) persists that model into
    ``context.json``. Reading it here, every poll and independently of new
    transcript items, is what lets a policy that gates on the active model
    (e.g. the session cost-budget hard cap, which only blocks expensive
    tiers) see the new model on the user's NEXT message — instead of one
    turn later, which is what happened when the model was derived solely
    from the next turn's transcript ``message.model``.

    The value posts VERBATIM — the harness's own spelling, never collapsed
    to a picker alias. Best-effort and idempotent: shares ``dedupe`` with
    the transcript path, so a no-op when the model is unchanged.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Claude bridge directory.
    :param dedupe: Shared per-session model dedupe state.
    """
    status_state = await asyncio.to_thread(read_claude_context_state, bridge_dir)
    # Without a statusLine, still retry a model a hook observed but failed to post.
    model = status_state.get("model") if status_state is not None else None
    await _post_model_change_if_new(
        client,
        session_id=session_id,
        dedupe=dedupe,
        model=model.strip() if isinstance(model, str) and model.strip() else None,
        rate_limit_gate=rate_limit_gate,
    )


async def _post_external_compaction_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    status: str,
) -> None:
    """
    Post one ``external_compaction_status`` event to the Sessions API.

    Brackets Claude Code's own compaction so the web UI can show its
    "Compacting conversation…" spinner while Claude runs the real
    compaction in the terminal. ``"in_progress"`` is sent from the
    ``PreCompact`` hook and ``"completed"`` from the post-compaction
    ``SessionStart`` (``source == "compact"``) hook; ``"failed"`` dismisses a
    stranded spinner when Claude declined to compact. The Omnigent server maps
    these to the ``response.compaction.in_progress`` /
    ``response.compaction.completed`` / ``response.compaction.failed`` SSE
    events the web client already renders.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param status: Compaction status value, ``"in_progress"``,
        ``"completed"``, or ``"failed"``.
    :returns: None.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_compaction_status",
            "data": {"status": status},
        },
    )
    resp.raise_for_status()


def _latest_compact_summary_uuid(
    transcript_path: Path,
    *,
    not_before: float | None = None,
    transcript_root: Path | None = None,
) -> str:
    """Return the summary uuid of the transcript's latest ``compact_boundary``.

    Raises while that boundary or its ``isCompactSummary`` record is not on
    disk yet, or when the boundary predates ``not_before`` (Claude writes it
    after ``PreCompact``, so an older one belongs to an earlier compaction);
    the caller retries instead of snapshotting the pre-compaction history.

    ``transcript_root``, set for a sandboxed session, confines the read to that root.
    """
    records: dict[str, dict[str, object]] = {}
    boundary: dict[str, object] | None = None
    summaries: list[dict[str, object]] = []
    with (
        transcript_path.open(encoding="utf-8")
        if transcript_root is None
        else io.TextIOWrapper(open_transcript(transcript_path, transcript_root), encoding="utf-8")
    ) as transcript:
        for line in transcript:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("uuid"), str):
                continue
            records[record["uuid"]] = record
            if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
                boundary = record
            elif record.get("type") == "user" and record.get("isCompactSummary") is True:
                summaries.append(record)
    if boundary is None:
        raise ValueError("Claude compaction boundary is not available yet")
    boundary_written_at = _transcript_timestamp(boundary.get("timestamp"))
    if not_before is not None and (
        boundary_written_at is None or boundary_written_at < not_before
    ):
        raise ValueError("Claude compaction boundary predates the pending compaction")
    summary_uuid = next(
        (
            summary["uuid"]
            for summary in reversed(summaries)
            if compaction_summary_boundary(records, summary) == boundary
        ),
        None,
    )
    if not isinstance(summary_uuid, str):
        raise ValueError("Claude compaction summary is not available yet")
    return summary_uuid


def _restore_preserved_compaction_messages(
    transcript_path: Path,
    messages: list[tuple[str, dict[str, object]]],
    *,
    expected_summary_uuid: str,
    transcript_root: Path | None = None,
) -> list[tuple[str, dict[str, object]]]:
    """Restore recent turns retained outside the summary's parent chain.

    The snapshot is bound to ``expected_summary_uuid``: its ``isCompactSummary``
    record and ``compact_boundary`` must already be in the transcript.
    Incomplete references raise so the caller retries instead of committing a
    snapshot that permanently drops retained context.

    Visibility matches claude_agent_sdk._internal.sessions._is_visible_message.

    ``transcript_root``, set for a sandboxed session, confines the read to that root.
    """
    preserved = preserved_compaction_snapshot(
        read_transcript_records(transcript_path, transcript_root=transcript_root),
        expected_summary_uuid,
    )
    if preserved is None:
        return messages
    snapshot = list(preserved.entries)
    included = preserved.covered

    # The SDK may have followed either the summary or the retained tail.
    # Replace that prefix while preserving turns that followed compaction.
    positions = {uid: i for i, (uid, _) in enumerate(messages)}
    prefix_end = max((positions[uid] for uid in included if uid in positions), default=-1)
    if prefix_end < 0:
        raise ValueError("Claude compaction snapshot does not match the active transcript")
    snapshot.extend(
        (uid, message) for uid, message in messages[prefix_end + 1 :] if uid not in included
    )
    return snapshot


def _confined_transcript_entries(path: Path, transcript_root: Path) -> list[dict[str, object]]:
    """Every JSON object line of a transcript, in file order, read under its root."""
    entries: list[dict[str, object]] = []
    with open_transcript(path, transcript_root) as transcript:
        for line in transcript:
            try:
                entry = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


async def _confined_session_messages(
    session_id: str, path: Path, transcript_root: Path
) -> list[SessionMessage]:
    """Claude's session messages, built by the SDK from a confined transcript read."""
    from claude_agent_sdk import (
        SessionKey,
        SessionStore,
        SessionStoreEntry,
        get_session_messages_from_store,
    )

    entries = cast(
        list[SessionStoreEntry],
        await asyncio.to_thread(_confined_transcript_entries, path, transcript_root),
    )

    class ConfinedTranscriptStore(SessionStore):
        """A read-only store that serves this one transcript's records."""

        @override
        async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
            return None

        @override
        async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
            return entries

    return await get_session_messages_from_store(ConfinedTranscriptStore(), session_id)


async def _persist_native_compaction_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    summary_override: str | None = None,
    summary_source_id: str | None = None,
    summary_not_before: float | None = None,
    allow_snapshot_fallback: bool = False,
) -> None:
    """
    Persist a compaction boundary item to the conversation store.

    Called when the forwarder observes a compaction-completed signal —
    either the transcript's ``isCompactSummary`` record (primary,
    durable) or the ``SessionStart source=compact`` hook (secondary).
    Queries the latest conversation item to use as ``last_item_id`` so
    session resume knows the compaction boundary — items before this
    marker are summarized and don't need to be loaded.

    Before writing the boundary, it reads the post-compaction
    transcript via ``get_session_messages`` and restores turns retained by
    Claude's compaction metadata. It includes them as ``compacted_messages``
    so session resume in ephemeral environments can reconstruct context
    without the CLI's local transcript files. Both paths bind the snapshot
    to one ``isCompactSummary`` record and raise until Claude has written
    it, so a completion hook processed before the boundary reaches disk
    retries instead of snapshotting the pre-compaction history.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Bridge directory path used to look up the
        Claude-native session id.
    :param summary_override: The continuation-summary text from a
        transcript ``isCompactSummary`` record, stored as the boundary's
        ``summary``. ``None`` (the hook-driven path, which has no summary
        text) falls back to a generic placeholder.
    :param summary_source_id: Transcript item source id for the
        ``isCompactSummary`` path. When supplied, the local snapshot must
        resolve the same Claude summary UUID; hook-driven calls omit it and
        bind to the transcript's latest ``compact_boundary`` instead.
    :param summary_not_before: Unix timestamp the completed compaction's
        ``PreCompact`` fired, for hook-driven calls. A latest boundary
        written before it belongs to an earlier compaction and is retried.
    :param allow_snapshot_fallback: Persist the unchanged SDK snapshot, or
        no snapshot if the SDK read failed, when the local retry budget is spent.
    :raises _CompactionSnapshotError: If the native snapshot cannot be read
        or reconstructed and fallback is not allowed.
    :raises httpx.HTTPError: If the boundary lookup or POST fails or is rejected.
        The caller must not advance its cursor or mark the boundary
        persisted when this raises.
    """
    # Find the last persisted item to use as the compaction boundary.
    try:
        resp = await client.get(
            f"/v1/sessions/{session_id}/items",
            params={"limit": 1, "order": "desc"},
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        # The lookup is an HTTP read, not the boundary POST. Keep its
        # failure distinguishable so a lost GET response cannot be treated
        # as ambiguous delivery of a boundary event.
        raise _CompactionItemsReadError(exc) from exc
    items = resp.json().get("data", [])
    last_item_id = items[0]["id"] if items else f"compact_boundary_{session_id}"

    native_messages: list[tuple[str, dict[str, object]]] | None = None
    sdk_message_count = 0
    transcript_path: Path | None = None
    try:
        expected_summary_uuid: str | None = None
        if summary_source_id is not None:
            suffix = ":0:compact_summary"
            if not summary_source_id.endswith(suffix):
                raise ValueError("Invalid compaction summary source id")
            expected_summary_uuid = summary_source_id[: -len(suffix)]
            if not expected_summary_uuid:
                raise ValueError("Missing compaction summary identity")
        from claude_agent_sdk import get_session_messages

        claude_sid = read_claude_session_id(bridge_dir)
        if not claude_sid:
            raise ValueError("Claude native session id is unavailable")
        transcript_root = sandboxed_transcript_root(bridge_dir)
        if transcript_root is None:
            msgs = await asyncio.to_thread(get_session_messages, claude_sid)
        else:
            # The SDK's file reader would open the transcript outside the session's
            # confinement, so its store reader gets the confined records instead.
            confined_path = read_transcript_path(bridge_dir)
            if confined_path is None:
                raise ValueError("Claude transcript path is unavailable")
            msgs = await _confined_session_messages(claude_sid, confined_path, transcript_root)
        if not isinstance(msgs, list) or not msgs:
            raise ValueError("Claude session reader returned no messages")
        native_messages = []
        for index, message in enumerate(msgs):
            raw_message = getattr(message, "message", None)
            role = getattr(message, "type", None)
            if role not in ("user", "assistant") or not isinstance(raw_message, dict):
                continue
            content = raw_message.get("content")
            if not isinstance(content, (str, list)):
                continue
            record_uuid = getattr(message, "uuid", None)
            if not isinstance(record_uuid, str) or not record_uuid:
                record_uuid = f"native-message-{index}"
            native_messages.append(
                (record_uuid, compaction_snapshot_message(role, raw_message, content))
            )
        if not native_messages:
            raise ValueError("Claude session reader returned no usable messages")
        sdk_message_count = len(native_messages)
        transcript_path = read_transcript_path(bridge_dir)
        if expected_summary_uuid is None:
            if transcript_path is None:
                raise ValueError("Claude transcript path is unavailable")
            expected_summary_uuid = await asyncio.to_thread(
                _latest_compact_summary_uuid,
                transcript_path,
                not_before=summary_not_before,
                transcript_root=sandboxed_transcript_root(bridge_dir),
            )
        if transcript_path is not None:
            native_messages = await asyncio.to_thread(
                _restore_preserved_compaction_messages,
                transcript_path,
                native_messages,
                expected_summary_uuid=expected_summary_uuid,
                transcript_root=sandboxed_transcript_root(bridge_dir),
            )
        if not any(message_id == expected_summary_uuid for message_id, _ in native_messages):
            raise ValueError("Claude compaction snapshot does not contain the active summary")
    except Exception as exc:
        if not allow_snapshot_fallback:
            raise _CompactionSnapshotError("Failed to read Claude compaction snapshot") from exc
        _logger.warning(
            "Claude compaction snapshot retry budget exhausted; session=%s "
            "using_sdk_fallback=%s error_type=%s",
            session_id,
            native_messages is not None,
            type(exc).__name__,
            exc_info=True,
            extra={"session_id": session_id},
        )
    compacted_messages: list[dict[str, object]] | None = None
    if native_messages is not None:
        compacted_messages = []
        for record_uuid, message in native_messages:
            snapshot_message = dict(message)
            try:
                _, forwarded_items = _transcript_items_from_entry(
                    {"type": message["role"], "uuid": record_uuid, "message": message},
                    line_number=0,
                    record_offset=None,
                    agent_name="claude-native",
                    current_response_id=None,
                )
            except (KeyError, TypeError, ValueError) as exc:
                _logger.warning(
                    "Unable to derive Claude compaction overlap identities; "
                    "session=%s error_type=%s",
                    session_id,
                    type(exc).__name__,
                    extra={"session_id": session_id},
                )
            else:
                snapshot_message["forwarded_source_ids"] = [
                    item.source_id for item in forwarded_items
                ]
            compacted_messages.append(snapshot_message)
    _logger.info(
        "Persisting Claude compaction snapshot; session=%s sdk_messages=%d "
        "snapshot_messages=%d transcript_found=%s",
        session_id,
        sdk_message_count,
        len(compacted_messages) if compacted_messages is not None else 0,
        transcript_path is not None,
        extra={"session_id": session_id},
    )

    summary = (
        summary_override
        if summary_override
        else "[Claude Code compaction — context was compacted in the terminal]"
    )
    event_data: dict[str, object] = {
        "summary": summary,
        "last_item_id": last_item_id,
        "model": "unknown",
        "token_count": 0,
    }
    if compacted_messages is not None:
        event_data["compacted_messages"] = compacted_messages

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "compaction",
            "data": event_data,
        },
    )
    resp.raise_for_status()


async def _patch_external_session_id(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    external_session_id: str,
) -> None:
    """
    PATCH the Omnigent conversation row with the Claude-native session id.

    The server's ``set_external_session_id`` store call is idempotent
    on same-value writes and rejects overwrite of an already-set
    different value with ``400 invalid_input``. Wrapper bridges should
    PATCH the value once when they first observe it from Claude.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param external_session_id: Runtime-native session id captured
        from a Claude hook event,
        e.g. ``"a1b2c3d4-1234-5678-9abc-def012345678"``.
    :returns: None.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    # Skip the response's spawn-tree usage aggregate: nothing reads it here,
    # and on a large tree it can outlast the client timeout.
    resp = await client.patch(
        f"/v1/sessions/{session_id}",
        params={"include_usage": "false"},
        json={"external_session_id": external_session_id},
    )
    resp.raise_for_status()


async def _maybe_sync_effort_from_slash_command(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    item: ClaudeTranscriptItem,
) -> None:
    """
    Mirror an in-pane ``/effort`` change onto the Omnigent session row.

    The pane changes the binary but doesn't touch AP; PATCH
    ``reasoning_effort`` (``silent=True`` to avoid re-injecting ``/effort``
    into the pane) so the pill tracks it. Best-effort — logged, not raised.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    :param item: A just-forwarded item; only a ``slash_command`` named
        ``"effort"`` triggers a PATCH.
    :returns: None.
    """
    if item.item_type != "slash_command" or item.data.get("name") != "effort":
        return
    arguments = item.data.get("arguments")
    if not isinstance(arguments, str):
        return
    # Bare level (set) or clear alias changes state; bare /effort is a show no-op.
    level = arguments.strip().lower()
    if level not in CLAUDE_EFFORTS and level not in EFFORT_CLEAR_VALUES:
        return
    try:
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"reasoning_effort": level, "silent": True},
        )
        resp.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "Failed to mirror in-pane /effort=%s to Omnigent session=%s; "
            "effort pill may lag until the next change",
            level,
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _forwarder_rejection_context(error: httpx.HTTPError) -> FailureContext:
    """Retain rejection metadata without copying echoed transcript content."""
    if not isinstance(error, httpx.HTTPStatusError):
        return {}
    context: FailureContext = {"http_status": error.response.status_code}
    try:
        body = error.response.json()
    except ValueError:
        return context
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and detail in _FORWARDER_REJECTION_REASONS:
        context["forwarder_rejection_reason"] = detail
    return context


async def _post_forwarder_failed_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    reason: str,
    source_id: str,
    http_error: httpx.HTTPError,
    response_id: str | None = None,
    report_id: str | None = None,
) -> None:
    """
    Best-effort publish a failed status after dropping a poison event.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param reason: Diagnostic reason for the failure event, e.g.
        ``"transcript item item-1 rejected"``.
    :param source_id: Retry key of the rejected hook or transcript item.
    :param http_error: The rejection that exhausted the delivery retry budget.
    :param response_id: Active turn's response id, so this ``failed``
        edge closes the streaming ``activeResponse`` for the matching
        turn rather than leaving its tool cards spinning. ``None`` when
        no turn id is known.
    :param report_id: The report id of the turn end this failure stands for, so the
        parent takes that turn once; ``None`` when it stands for none.
    :returns: None.
    """
    try:
        await post_external_session_status(
            client,
            session_id=session_id,
            status="failed",
            output=reason,
            response_id=response_id,
            report_id=report_id,
            failure_context={
                "failure_id": native_failure_id("forwarder_delivery", session_id, source_id),
                "failure_source": "forwarder_delivery",
                "forwarder_source_id": source_id,
                "native_harness": "claude-native",
                "detail_source": "forwarder_delivery_error",
                "failure_decision": "session_failed",
                "runner_version": VERSION,
                **_forwarder_rejection_context(http_error),
            },
        )
    except httpx.HTTPError:
        _logger.warning(
            "Failed to publish Claude forwarder failure status; session=%s reason=%s",
            session_id,
            reason,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _log_session_not_bound_once(
    dedupe: _ForwardDedupeState,
    *,
    session_id: str,
    source_id: str,
) -> None:
    """
    Log that a session left this runner, once per session.

    :param dedupe: Forwarder state remembering the session already logged.
    :param session_id: Omnigent session/conversation id.
    :param source_id: Source id of the dropped transcript item, e.g.
        ``"item-1:0:message"``; never the item content.
    :returns: None.
    """
    if dedupe.session_not_bound_logged_for == session_id:
        return
    dedupe.session_not_bound_logged_for = session_id
    _logger.info(
        "Claude transcript item dropped: session is no longer bound to this runner; "
        "session=%s source_id=%s",
        session_id,
        source_id,
        extra=debug_event(
            "claude_forwarder_session_not_bound",
            session_id=session_id,
            source_id=source_id,
        ),
    )


async def _post_external_session_todos(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    todos: list[dict[str, object]],
) -> None:
    """
    Post one ``external_session_todos`` event to the Sessions API.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    :param todos: Current Claude todo list, e.g.
        ``[{"content": "Write tests", "status": "in_progress",
        "activeForm": "Writing tests"}]``.
    :returns: None.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_session_todos", "data": {"todos": todos}},
    )
    resp.raise_for_status()


def _is_permanent_http_error(exc: httpx.HTTPError) -> bool:
    """
    Return whether ``exc`` is a permanent Omnigent rejection.

    :param exc: HTTP exception raised while posting an Omnigent event.
    :returns: ``True`` for non-transient 4xx status responses,
        otherwise ``False``.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    status_code = exc.response.status_code
    return 400 <= status_code < 500 and status_code not in _HTTP_TRANSIENT_STATUS_CODES


def _is_session_not_bound(exc: httpx.HTTPError) -> bool:
    """
    Return whether ``exc`` means the session no longer belongs to this runner.

    The runner event tunnel answers 403 for a session that was moved to another
    runner while this runner's Claude pane and forwarder stayed alive.

    :param exc: HTTP exception raised while posting an Omnigent event.
    :returns: ``True`` for a 403 status response, otherwise ``False``.
    """
    return _http_status_for_log(exc) == 403


def _is_subagent_delivery_not_confirmed(exc: httpx.HTTPError) -> bool:
    """
    Return whether ``exc`` is a runner ``subagent_delivery_not_confirmed`` 503.

    The runner returns this application-level 503 when a terminal sub-agent
    payload could not be delivered to the parent inbox (no work entry / inbox).
    It is a bounded-retry class, distinct from a generic transient 5xx. The
    server relays it as a ``runner_unavailable`` 503 quoting the runner body.

    :param exc: HTTP exception raised while posting an Omnigent event.
    :returns: ``True`` only for a 503 whose JSON body carries
        ``error == "subagent_delivery_not_confirmed"``, or whose
        ``runner_unavailable`` error message quotes that runner body.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    if exc.response.status_code != 503:
        return False
    try:
        body = exc.response.json()
    except Exception:  # noqa: BLE001 — best-effort body parse
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if error == "subagent_delivery_not_confirmed":
        return True
    return (
        isinstance(error, dict)
        and error.get("code") == ErrorCode.RUNNER_UNAVAILABLE
        and "subagent_delivery_not_confirmed" in str(error.get("message", ""))
    )


def _http_status_for_log(exc: httpx.HTTPError) -> int | None:
    """
    Extract an HTTP status code from ``exc`` when present.

    :param exc: HTTP exception raised while posting an Omnigent event.
    :returns: Numeric HTTP status code, or ``None`` for transport
        failures that did not receive a response.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def _read_hook_state(bridge_dir: Path) -> HookForwardState | None:
    """
    Read the durable hook forwarder cursor from the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :returns: Cursor state, or ``None`` if no usable state exists.
    """
    try:
        raw = json.loads((bridge_dir / _HOOK_STATE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(raw, dict):
        return None
    event_cursor = raw.get("event_cursor")
    byte_offset = raw.get("byte_offset")
    cursor_fingerprint = raw.get("cursor_fingerprint")
    posted_compaction_status_key = raw.get("posted_compaction_status_key")
    if not isinstance(event_cursor, int) or event_cursor < 0:
        return None
    if byte_offset is not None and (not isinstance(byte_offset, int) or byte_offset < 0):
        return None
    if cursor_fingerprint is not None and not isinstance(cursor_fingerprint, str):
        return None
    if posted_compaction_status_key is not None and not isinstance(
        posted_compaction_status_key, str
    ):
        return None
    return HookForwardState(
        event_cursor=event_cursor,
        byte_offset=byte_offset,
        cursor_fingerprint=cursor_fingerprint,
        posted_compaction_status_key=posted_compaction_status_key,
    )


def _write_hook_state(bridge_dir: Path, state: HookForwardState) -> None:
    """
    Write the durable hook forwarder cursor to the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "event_cursor": state.event_cursor,
        "updated_at": time.time(),
    }
    if state.byte_offset is not None:
        payload["byte_offset"] = state.byte_offset
    if state.cursor_fingerprint is not None:
        payload["cursor_fingerprint"] = state.cursor_fingerprint
    if state.posted_compaction_status_key is not None:
        payload["posted_compaction_status_key"] = state.posted_compaction_status_key
    _write_json_atomic(bridge_dir / _HOOK_STATE_FILE, payload)


async def _write_hook_state_async(
    bridge_dir: Path,
    state: HookForwardState,
    *,
    pending_settled_response_id: str | None = None,
    pending_settled_at: float | None = None,
) -> None:
    """Persist a terminal latch before the hook cursor makes its edge unreplayable.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :param pending_settled_response_id: Acknowledged turn's pending settlement.
    :param pending_settled_at: Timestamp of the pending Stop edge.
    :returns: None.
    """
    if pending_settled_response_id is not None:
        transcript_state = await asyncio.to_thread(_read_forward_state, bridge_dir)
        if transcript_state is not None:
            await _write_forward_state_async(
                bridge_dir,
                replace(
                    transcript_state,
                    pending_settled_response_id=pending_settled_response_id,
                    pending_settled_at=pending_settled_at,
                ),
            )
    await asyncio.to_thread(_write_hook_state, bridge_dir, state)


def _read_compaction_state(bridge_dir: Path) -> CompactionForwardState:
    """
    Read the durable compaction-reconciliation state.

    :param bridge_dir: Native Claude bridge directory.
    :returns: The persisted state, or a fresh empty state when no usable
        file exists (missing, corrupt, or malformed).
    """
    try:
        raw = json.loads((bridge_dir / _COMPACTION_STATE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return CompactionForwardState()
    if not isinstance(raw, dict):
        return CompactionForwardState()
    last_seq = raw.get("last_seq")
    if not isinstance(last_seq, int) or last_seq < 0:
        last_seq = 0
    last_precompact_cursor = raw.get("last_precompact_cursor")
    if not isinstance(last_precompact_cursor, int) or last_precompact_cursor < 0:
        last_precompact_cursor = 0
    expect_completion_ack = bool(raw.get("expect_completion_ack"))
    expect_completion_ack_seq = raw.get("expect_completion_ack_seq")
    if not isinstance(expect_completion_ack_seq, int) or expect_completion_ack_seq < 0:
        expect_completion_ack_seq = 0
    persisted_raw = raw.get("persisted_seqs")
    persisted_seqs: tuple[int, ...] = ()
    if isinstance(persisted_raw, list):
        persisted_seqs = tuple(s for s in persisted_raw if isinstance(s, int) and s >= 0)[
            -_MAX_PERSISTED_COMPACTION_SEQS:
        ]
    pending: _PendingCompaction | None = None
    pending_raw = raw.get("pending")
    if isinstance(pending_raw, dict):
        seq = pending_raw.get("seq")
        if isinstance(seq, int) and seq >= 0:
            sid = pending_raw.get("claude_session_id")
            tpath = pending_raw.get("transcript_path")
            seen_at = pending_raw.get("seen_at")
            pending = _PendingCompaction(
                seq=seq,
                claude_session_id=sid if isinstance(sid, str) else None,
                transcript_path=tpath if isinstance(tpath, str) else None,
                seen_at=seen_at if isinstance(seen_at, (int, float)) else None,
            )
    return CompactionForwardState(
        pending=pending,
        last_seq=last_seq,
        persisted_seqs=persisted_seqs,
        last_precompact_cursor=last_precompact_cursor,
        expect_completion_ack=expect_completion_ack,
        expect_completion_ack_seq=expect_completion_ack_seq,
    )


def _write_compaction_state(bridge_dir: Path, state: CompactionForwardState) -> None:
    """
    Write the durable compaction-reconciliation state atomically.

    :param bridge_dir: Native Claude bridge directory.
    :param state: State to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "last_seq": state.last_seq,
        "persisted_seqs": list(state.persisted_seqs),
        "last_precompact_cursor": state.last_precompact_cursor,
        "expect_completion_ack": state.expect_completion_ack,
        "expect_completion_ack_seq": state.expect_completion_ack_seq,
        "updated_at": time.time(),
    }
    if state.pending is not None:
        pending_payload: dict[str, object] = {"seq": state.pending.seq}
        if state.pending.claude_session_id is not None:
            pending_payload["claude_session_id"] = state.pending.claude_session_id
        if state.pending.transcript_path is not None:
            pending_payload["transcript_path"] = state.pending.transcript_path
        if state.pending.seen_at is not None:
            pending_payload["seen_at"] = state.pending.seen_at
        payload["pending"] = pending_payload
    _write_json_atomic(bridge_dir / _COMPACTION_STATE_FILE, payload)


async def _note_precompact(
    bridge_dir: Path,
    *,
    claude_session_id: str | None,
    transcript_path: str | None,
    event_cursor: int | None = None,
    recorded_at: float | None = None,
) -> None:
    """
    Record that a ``PreCompact`` fired, minting a fresh pending token.

    Increments ``last_seq`` and installs a new :class:`_PendingCompaction`
    so the next completion signal (transcript summary or compact
    ``SessionStart``) has a token to consume. A pending from a prior
    compaction whose boundary never persisted is overwritten — the newer
    compaction supersedes it (its summary reflects the newer boundary).

    Idempotent per hook edge: each poll scans hook records twice — a
    pre-items prescan mints the token *before* the same poll's transcript
    summary is processed (closing the consumer-before-minter race), and the
    main hook phase would otherwise mint it a second time. When
    ``event_cursor`` is supplied, a ``PreCompact`` at or below the highest
    already-minted cursor is a no-op, so the two scans converge on exactly
    one token per edge. ``event_cursor=None`` preserves the legacy
    always-mint behaviour for callers without a cursor (e.g. tests).

    :param bridge_dir: Native Claude bridge directory.
    :param claude_session_id: Claude session uuid from the hook, or ``None``.
    :param transcript_path: Claude transcript path from the hook, or ``None``.
    :param event_cursor: Hook ``event_cursor`` of this ``PreCompact`` record,
        or ``None`` to always mint (no idempotency key).
    :param recorded_at: Unix timestamp the hook process recorded the
        ``PreCompact``, or ``None`` to leave the token undated. The hook-driven
        snapshot only binds to a boundary written after this stamp, so a late
        poll must not date the token later than the hook fired.
    :returns: None.
    """

    def _mutate() -> None:
        state = _read_compaction_state(bridge_dir)
        if event_cursor is not None and event_cursor <= state.last_precompact_cursor:
            # Already minted for this hook edge (the other of the two
            # per-poll scans got here first) — do not re-mint.
            return
        next_seq = state.last_seq + 1
        _write_compaction_state(
            bridge_dir,
            CompactionForwardState(
                pending=_PendingCompaction(
                    seq=next_seq,
                    claude_session_id=claude_session_id,
                    transcript_path=transcript_path,
                    seen_at=recorded_at,
                ),
                last_seq=next_seq,
                persisted_seqs=state.persisted_seqs,
                last_precompact_cursor=(
                    event_cursor if event_cursor is not None else state.last_precompact_cursor
                ),
                # A fresh compaction cycle opens: any trailing completion ack
                # we were still expecting belonged to the previous cycle and
                # is now moot.
                expect_completion_ack=False,
                expect_completion_ack_seq=0,
            ),
        )

    await asyncio.to_thread(_mutate)


def _compaction_identifiers_match(
    pending: _PendingCompaction,
    *,
    claude_session_id: str | None,
    transcript_path: str | None,
) -> bool:
    """
    Whether a completion signal correlates to a pending compaction.

    A missing identifier on either side is a wildcard: the transcript
    ``isCompactSummary`` record carries no session id, and some hooks omit
    the transcript path, so a strict equality gate would never match.
    Correlation fails only when both sides supply a value and they differ.

    :param pending: The in-flight compaction token.
    :param claude_session_id: Session uuid of the completion signal, or ``None``.
    :param transcript_path: Transcript path of the completion signal, or ``None``.
    :returns: ``True`` when the signal may complete this compaction.
    """
    if (
        pending.claude_session_id is not None
        and claude_session_id is not None
        and pending.claude_session_id != claude_session_id
    ):
        return False
    if (
        pending.transcript_path is not None
        and transcript_path is not None
        and pending.transcript_path != transcript_path
    ):
        return False
    return True


async def _consume_pending_compaction(
    bridge_dir: Path,
    *,
    claude_session_id: str | None,
    transcript_path: str | None,
) -> int | None:
    """
    Return the pending compaction's ``seq`` if this signal should persist it.

    Returns ``None`` (do not persist) when there is no pending compaction,
    when the identifiers do not correlate, or when the pending ``seq`` was
    already persisted (a crash/restart or cursor rewind re-reading the
    summary). This does NOT clear the pending — the caller clears it via
    :func:`_mark_compaction_persisted` only after the boundary POST
    succeeds, so a failed persist is retried on the next poll.

    :param bridge_dir: Native Claude bridge directory.
    :param claude_session_id: Session uuid of the completion signal, or ``None``.
    :param transcript_path: Transcript path of the completion signal, or ``None``.
    :returns: The ``seq`` to persist, or ``None`` to skip.
    """

    def _check() -> int | None:
        state = _read_compaction_state(bridge_dir)
        pending = state.pending
        if pending is None:
            return None
        if pending.seq in state.persisted_seqs:
            return None
        if not _compaction_identifiers_match(
            pending,
            claude_session_id=claude_session_id,
            transcript_path=transcript_path,
        ):
            return None
        return pending.seq

    return await asyncio.to_thread(_check)


async def _pending_compaction_seen_at(bridge_dir: Path, seq: int) -> float | None:
    """
    Return when the pending ``PreCompact`` for ``seq`` fired, if known.

    :param bridge_dir: Native Claude bridge directory.
    :param seq: The pending compaction sequence number being completed.
    :returns: The token's ``seen_at``, or ``None`` when ``seq`` is not the
        pending token or the token was minted by a standalone completion.
        Standalone tokens carry neither a session id nor a transcript path;
        older forwarders stamped them with the hook's poll time, which must
        not date the boundary. They therefore have no lower bound: a standalone
        completion processed before Claude writes the new records binds to the
        newest boundary already on disk.
    """

    def _read() -> float | None:
        pending = _read_compaction_state(bridge_dir).pending
        if pending is None or pending.seq != seq:
            return None
        if pending.claude_session_id is None and pending.transcript_path is None:
            return None
        return pending.seen_at

    return await asyncio.to_thread(_read)


async def _mark_compaction_persisted(
    bridge_dir: Path,
    seq: int,
    *,
    expect_completion_ack: bool = False,
) -> None:
    """
    Record that the boundary for ``seq`` was persisted; clear the token.

    Adds ``seq`` to ``persisted_seqs`` (bounded) and clears ``pending`` when
    it matches, so neither completion signal re-persists the same boundary.

    :param bridge_dir: Native Claude bridge directory.
    :param seq: The compaction sequence number whose boundary POST succeeded.
    :param expect_completion_ack: Set ``True`` only when the transcript
        ``isCompactSummary`` path persisted this boundary, so a paired
        ``SessionStart source=compact`` hook that trails it is absorbed
        rather than treated as a fresh standalone compaction. The hook and
        standalone paths leave it ``False``.
    :returns: None.
    """

    def _mutate() -> None:
        state = _read_compaction_state(bridge_dir)
        persisted = tuple(state.persisted_seqs)
        if seq not in persisted:
            persisted = (*persisted, seq)[-_MAX_PERSISTED_COMPACTION_SEQS:]
        pending = state.pending
        if pending is not None and pending.seq == seq:
            pending = None
        _write_compaction_state(
            bridge_dir,
            CompactionForwardState(
                pending=pending,
                last_seq=state.last_seq,
                persisted_seqs=persisted,
                last_precompact_cursor=state.last_precompact_cursor,
                expect_completion_ack=expect_completion_ack,
                # Bind the ack window to THIS boundary's seq so a trailing
                # completion hook is only absorbed as an ack for the exact
                # compaction the transcript path just persisted, never a
                # different one whose PreCompact also went missing (P2-1).
                expect_completion_ack_seq=(seq if expect_completion_ack else 0),
            ),
        )

    await asyncio.to_thread(_mutate)


async def _note_transcript_summary_without_token(bridge_dir: Path) -> None:
    """
    Close the completion-ack window when a summary finds no pending token.

    An ``isCompactSummary`` record with no consumable token is either a
    historical/replayed summary or the leading edge of a NEW compaction
    whose ``PreCompact`` was dropped. Either way the previous
    transcript-persist's ack window is over: clear ``expect_completion_ack``
    so a ``SessionStart source=compact`` hook that follows THIS summary is
    correctly treated as a standalone boundary to persist, not as a trailing
    ack to absorb.

    :param bridge_dir: Native Claude bridge directory.
    :returns: None.
    """

    def _mutate() -> None:
        state = _read_compaction_state(bridge_dir)
        if not state.expect_completion_ack:
            return
        _write_compaction_state(
            bridge_dir,
            CompactionForwardState(
                pending=state.pending,
                last_seq=state.last_seq,
                persisted_seqs=state.persisted_seqs,
                last_precompact_cursor=state.last_precompact_cursor,
                expect_completion_ack=False,
                expect_completion_ack_seq=0,
            ),
        )

    await asyncio.to_thread(_mutate)


async def _discard_pending_compaction(bridge_dir: Path, seq: int) -> bool:
    """
    Drop the in-flight ``PreCompact`` token for ``seq`` that will never complete.

    Called when a ``/compact`` refusal ("Not enough messages to compact.")
    is observed: Claude fired ``PreCompact`` (raising the spinner) but then
    aborted, so neither completion signal will ever arrive. Clears the
    pending token so a later, genuine compaction reconciles cleanly, and
    closes any completion-ack window.

    Scoped to ``seq``: only the token the refusal belongs to is dropped. A
    later, genuine compaction (a higher seq) is left untouched, so a stale or
    mis-paired refusal can never discard a live compaction's boundary token.

    :param bridge_dir: Native Claude bridge directory.
    :param seq: The refused compaction's ``PreCompact`` seq to drop.
    :returns: ``True`` when the pending token for ``seq`` was cleared,
        ``False`` when no such token is pending (so the caller skips the
        dismissal post).
    """

    def _mutate() -> bool:
        state = _read_compaction_state(bridge_dir)
        if state.pending is None or state.pending.seq != seq:
            return False
        _write_compaction_state(
            bridge_dir,
            CompactionForwardState(
                pending=None,
                last_seq=state.last_seq,
                persisted_seqs=state.persisted_seqs,
                last_precompact_cursor=state.last_precompact_cursor,
                expect_completion_ack=False,
                expect_completion_ack_seq=0,
            ),
        )
        return True

    return await asyncio.to_thread(_mutate)


async def _maybe_dismiss_stranded_compaction_spinner(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    seq: int,
) -> None:
    """
    Dismiss the "Compacting…" spinner when Claude declines to compact.

    Called after the hook phase for a ``/compact`` refusal
    (``is_compact_noop``) whose own ``PreCompact`` seq is ``seq``. Claude
    fired ``PreCompact`` first, so the forwarder already posted
    ``external_compaction_status: in_progress`` and the web UI is showing
    the spinner. No ``isCompactSummary`` record or ``SessionStart
    source=compact`` hook follows a refusal, so without this the spinner is
    stranded forever. Post ``failed`` (which the web UI maps to
    ``response.compaction.failed`` → remove the loading block) and drop the
    dangling ``PreCompact`` token. Best-effort — logged, not raised.

    No-op when ``seq`` is no longer the pending token (the ``PreCompact`` was
    missed so no spinner is up, or an unrelated compaction has since
    superseded it) — that's the guard against dismissing a genuine
    compaction's spinner or discarding its boundary token.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Claude bridge directory.
    :param seq: The refused compaction's own ``PreCompact`` seq.
    :returns: None.
    """
    if not await _discard_pending_compaction(bridge_dir, seq):
        return
    try:
        await _post_external_compaction_status(
            client,
            session_id=session_id,
            status="failed",
        )
    except httpx.HTTPError:
        _logger.warning(
            "Failed to dismiss stranded compaction spinner after a /compact refusal; session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _claim_standalone_completion(bridge_dir: Path) -> int | None:
    """
    Resolve a completion hook that found no pending ``PreCompact`` token.

    Restores the legacy standalone-completion safety. A
    ``SessionStart source=compact`` (compaction *completed*) can arrive with
    no live token for two reasons, which must be handled differently:

    * The transcript ``isCompactSummary`` path already persisted this
      compaction and set ``expect_completion_ack`` for its ``seq`` — this
      hook is the trailing duplicate completion signal. Absorb it (clear
      the window, return ``None``): re-persisting would write a second boundary.
    * No boundary is expected — the ``PreCompact`` was dropped or the
      forwarder attached after it fired, so neither the transcript path nor a
      token exists to persist the boundary. Mint a fresh monotonic ``seq``,
      install it as the pending token (so a later transcript summary
      reconciles against the same sequence), and return it for the caller to
      persist. On POST failure the caller leaves the token set for retry.

    The ack window is bound to the ``seq`` it was armed for
    (``expect_completion_ack_seq``). A hook is absorbed *only* when that seq
    is present in ``persisted_seqs`` — the completion was
    durably accounted for. This closes the compound-miss lost-boundary
    hazard (P2-1): if compaction A persists via the transcript path, A's
    completion hook never fires (so the flag stays armed), and a later
    compaction B's ``PreCompact`` is *also* dropped, B's completion hook would
    otherwise be swallowed as A's stale ack and B's boundary lost. Requiring
    the armed seq to be persisted does not by itself distinguish A's late hook
    from B's hook (both correlate to the same session and A's seq is
    persisted), so absorption stays one-shot: the window is closed the first
    time it is consumed, and any *further* completion hook with no armed ack
    falls through to a standalone persist. The residual — A's real trailing
    hook arriving *after* B's boundary already reused the one-shot window — is
    an at-most-once duplicate boundary (deduped downstream / benign on
    resume), which we accept over a lost boundary. If the flag is armed but
    its seq is not persisted (corrupt/partial state, or a legacy file with no
    recorded seq), we bias to safe and persist rather than absorb.

    :param bridge_dir: Native Claude bridge directory.
    :returns: The ``seq`` to persist for a genuine standalone boundary, or
        ``None`` when the hook is a trailing ack (already persisted) or a
        pending token appeared concurrently.
    """

    def _mutate() -> int | None:
        state = _read_compaction_state(bridge_dir)
        if state.pending is not None:
            # A token appeared between the caller's consume and this
            # mutation — the standard consume path owns it, do not mint.
            return None
        ack_seq = state.expect_completion_ack_seq
        ack_is_genuine = (
            state.expect_completion_ack and ack_seq > 0 and ack_seq in state.persisted_seqs
        )
        if ack_is_genuine:
            # Trailing completion hook for the transcript-persisted boundary
            # ``ack_seq`` (which is confirmed stored). Absorb it and close the
            # one-shot window so a subsequent hook — e.g. a different
            # compaction whose PreCompact was dropped — is NOT swallowed as a
            # stale ack (P2-1).
            _write_compaction_state(
                bridge_dir,
                CompactionForwardState(
                    pending=None,
                    last_seq=state.last_seq,
                    persisted_seqs=state.persisted_seqs,
                    last_precompact_cursor=state.last_precompact_cursor,
                    expect_completion_ack=False,
                    expect_completion_ack_seq=0,
                ),
            )
            return None
        if state.expect_completion_ack:
            # Flag armed but its seq is not persisted (corrupt/partial write,
            # or a legacy state file with no recorded seq). Bias to safe: fall
            # through and persist a fresh boundary rather than absorb a hook we
            # cannot prove is a duplicate — a lost boundary reloads the full
            # pre-compaction history on resume, far worse than an at-most-once
            # duplicate. Clear the stale window as we go.
            _logger.warning(
                "Compaction completion-ack armed for seq=%s not in persisted_seqs=%s; "
                "persisting standalone boundary rather than absorbing (bias-to-safe)",
                ack_seq,
                state.persisted_seqs,
            )
        next_seq = state.last_seq + 1
        _write_compaction_state(
            bridge_dir,
            CompactionForwardState(
                pending=_PendingCompaction(
                    seq=next_seq,
                    claude_session_id=None,
                    transcript_path=None,
                ),
                last_seq=next_seq,
                persisted_seqs=state.persisted_seqs,
                last_precompact_cursor=state.last_precompact_cursor,
                expect_completion_ack=False,
                expect_completion_ack_seq=0,
            ),
        )
        return next_seq

    return await asyncio.to_thread(_mutate)


def _usage_from_status_state(state: dict[str, object]) -> dict[str, float] | None:
    """
    Convert statusLine ``current_usage`` (+ cost) into the Omnigent usage shape.

    Sums input + cache_creation + cache_read for ``context_tokens``
    (matches claude-hud's ``getTotalTokens``: only input-side tokens
    occupy the next prompt's budget). When the statusLine also captured
    Claude Code's cumulative ``total_cost_usd``, it's surfaced as
    ``cumulative_cost_usd`` so the server can persist native session cost
    (SET semantics). Returns ``None`` when the state has no usable
    ``current_usage`` so the caller falls back to the JSONL-derived value.

    :param state: Parsed ``context.json`` payload.
    :returns: Usage dict (token counts plus optional
        ``cumulative_cost_usd``), or ``None``.
    """
    usage = state.get("current_usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    if not isinstance(input_tokens, int):
        return None
    cc = usage.get("cache_creation_input_tokens")
    cr = usage.get("cache_read_input_tokens")
    output_tokens = usage.get("output_tokens")
    cc_i = cc if isinstance(cc, int) else 0
    cr_i = cr if isinstance(cr, int) else 0
    out_i = output_tokens if isinstance(output_tokens, int) else 0
    # Token counts stay ``int`` (the server validates context_tokens with
    # ``isinstance(int)``); only ``cumulative_cost_usd`` is a float. ``float``
    # annotation is fine — ``int`` is a subtype under the numeric tower.
    result: dict[str, float] = {
        "context_tokens": input_tokens + cc_i + cr_i,
        "input_tokens": input_tokens,
        "output_tokens": out_i,
    }
    total_cost = state.get("total_cost_usd")
    if (
        isinstance(total_cost, (int, float))
        and not isinstance(total_cost, bool)
        and total_cost >= 0
    ):
        result["cumulative_cost_usd"] = float(total_cost)
    return result


def _bounded_seen_source_ids(seen_source_ids: list[str]) -> tuple[str, ...]:
    """
    Return a bounded tuple of recently forwarded source ids.

    :param seen_source_ids: Source ids accumulated in observation
        order.
    :returns: Tuple capped to the most recent source ids. The cap
        prevents the state file from growing without bound while
        retaining enough idempotency history for retries.
    """
    return tuple(seen_source_ids[-_MAX_SEEN_SOURCE_IDS:])


def _read_forward_state(bridge_dir: Path) -> TranscriptForwardState | None:
    """
    Read the durable forwarder cursor from the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :returns: Cursor state, or ``None`` if no usable state exists.
    """
    try:
        raw = json.loads((bridge_dir / _FORWARDER_STATE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(raw, dict):
        return None
    transcript_path = raw.get("transcript_path")
    line_cursor = raw.get("line_cursor")
    byte_offset = raw.get("byte_offset")
    current_response_id = raw.get("current_response_id")
    api_error_response_id = raw.get("api_error_response_id")
    settled_response_id = raw.get("settled_response_id")
    pending_settled_response_id = raw.get("pending_settled_response_id")
    pending_settled_at = raw.get("pending_settled_at")
    settled_at = raw.get("settled_at")
    stop_hook_feedback_at = raw.get("stop_hook_feedback_at")
    cursor_fingerprint = raw.get("cursor_fingerprint")
    rewound_parent_uuid = raw.get("rewound_parent_uuid")
    rewound_resume_offset = raw.get("rewound_resume_offset")
    seen_source_ids = raw.get("seen_source_ids", [])
    if not isinstance(transcript_path, str) or not isinstance(line_cursor, int):
        return None
    if line_cursor < 0:
        return None
    if byte_offset is not None and (not isinstance(byte_offset, int) or byte_offset < 0):
        return None
    if current_response_id is not None and not isinstance(current_response_id, str):
        return None
    if not isinstance(api_error_response_id, str) or not api_error_response_id:
        api_error_response_id = None
    if settled_response_id is not None and not isinstance(settled_response_id, str):
        settled_response_id = None
    if pending_settled_response_id is not None and not isinstance(
        pending_settled_response_id, str
    ):
        pending_settled_response_id = None
    if pending_settled_response_id is None or type(pending_settled_at) not in (int, float):
        pending_settled_at = None
    if settled_response_id is None or type(settled_at) not in (int, float):
        settled_at = None
    if type(stop_hook_feedback_at) not in (int, float):
        stop_hook_feedback_at = None
    if cursor_fingerprint is not None and not isinstance(cursor_fingerprint, str):
        return None
    if not isinstance(seen_source_ids, list) or not all(
        isinstance(source_id, str) for source_id in seen_source_ids
    ):
        seen_source_ids = []
    return TranscriptForwardState(
        transcript_path=Path(transcript_path),
        line_cursor=line_cursor,
        byte_offset=byte_offset,
        current_response_id=current_response_id,
        seen_source_ids=tuple(seen_source_ids),
        cursor_fingerprint=cursor_fingerprint,
        settled_response_id=settled_response_id,
        pending_settled_response_id=pending_settled_response_id,
        pending_settled_at=pending_settled_at,
        settled_at=settled_at,
        stop_hook_feedback_at=stop_hook_feedback_at,
        api_error_context=normalize_failure_context(raw.get("api_error_context")) or None,
        api_error_response_id=api_error_response_id,
        rewound_parent_uuid=rewound_parent_uuid if isinstance(rewound_parent_uuid, str) else None,
        rewound_resume_offset=rewound_resume_offset
        if isinstance(rewound_resume_offset, int) and not isinstance(rewound_resume_offset, bool)
        else None,
    )


def _write_forward_state(bridge_dir: Path, state: TranscriptForwardState) -> None:
    """
    Write the durable forwarder cursor to the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "transcript_path": str(state.transcript_path),
        "line_cursor": state.line_cursor,
        "current_response_id": state.current_response_id,
        "settled_response_id": state.settled_response_id,
        "pending_settled_response_id": state.pending_settled_response_id,
        "pending_settled_at": state.pending_settled_at,
        "settled_at": state.settled_at,
        "stop_hook_feedback_at": state.stop_hook_feedback_at,
        "seen_source_ids": list(state.seen_source_ids),
        "updated_at": time.time(),
    }
    if state.byte_offset is not None:
        payload["byte_offset"] = state.byte_offset
    if state.cursor_fingerprint is not None:
        payload["cursor_fingerprint"] = state.cursor_fingerprint
    if state.rewound_parent_uuid is not None:
        payload["rewound_parent_uuid"] = state.rewound_parent_uuid
    if state.rewound_resume_offset is not None:
        payload["rewound_resume_offset"] = state.rewound_resume_offset
    if state.api_error_context is not None:
        payload["api_error_context"] = normalize_failure_context(state.api_error_context)
        if state.api_error_response_id is not None:
            payload["api_error_response_id"] = state.api_error_response_id
    _write_json_atomic(bridge_dir / _FORWARDER_STATE_FILE, payload)


async def _write_forward_state_async(
    bridge_dir: Path,
    state: TranscriptForwardState,
) -> None:
    """
    Persist transcript state without blocking the asyncio event loop.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :returns: None.
    """
    await asyncio.to_thread(_write_forward_state, bridge_dir, state)


def _read_delta_forward_state(bridge_dir: Path) -> DeltaForwardState:
    """
    Read the durable delta-forwarder cursor from the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :returns: Persisted cursor, or a fresh ``byte_offset=0`` state when
        none exists or it is unusable. Starting from ``0`` re-reads the
        deltas file; the ``(message_id, index)`` dedupe ring and the
        frontend's own provisional buffer absorb any re-sent chunks.
    """
    try:
        raw = json.loads((bridge_dir / _DELTA_STATE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return DeltaForwardState()
    if not isinstance(raw, dict):
        return DeltaForwardState()
    byte_offset = raw.get("byte_offset")
    if not isinstance(byte_offset, int) or byte_offset < 0:
        return DeltaForwardState()
    return DeltaForwardState(byte_offset=byte_offset)


def _write_delta_forward_state(bridge_dir: Path, state: DeltaForwardState) -> None:
    """
    Write the durable delta-forwarder cursor to the bridge directory.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json_atomic(
        bridge_dir / _DELTA_STATE_FILE,
        {"byte_offset": state.byte_offset, "updated_at": time.time()},
    )


async def _write_delta_forward_state_async(
    bridge_dir: Path,
    state: DeltaForwardState,
) -> None:
    """
    Persist delta state without blocking the asyncio event loop.

    :param bridge_dir: Native Claude bridge directory.
    :param state: Cursor state to persist.
    :returns: None.
    """
    await asyncio.to_thread(_write_delta_forward_state, bridge_dir, state)


def _transcript_end_offset(transcript_path: Path, transcript_root: Path | None = None) -> int:
    """
    Return the byte offset after the last complete transcript record.

    :param transcript_path: Claude transcript path.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: Offset after the last newline-terminated record, or
        ``0`` when the transcript does not exist or has only a
        partial first record.
    """
    return _complete_jsonl_end_offset(transcript_path, transcript_root)


def _hook_end_offset(bridge_dir: Path) -> int:
    """
    Return the byte offset after the last complete hook JSONL record.

    :param bridge_dir: Native Claude bridge directory.
    :returns: Offset after the last newline-terminated hook record, or
        ``0`` when no complete hook record exists yet.
    """
    return _complete_jsonl_end_offset(bridge_dir / _HOOKS_FILE)


def _poll_snapshot(
    hooks_file: Path, transcript_path: Path, transcript_root: Path | None = None
) -> tuple[int | None, int]:
    """
    Fix what one poll treats as already written: the hooks file, then the transcript.

    Claude writes a turn's reply before firing Stop, so hooks are sampled first:
    capture hooks first so Stop cannot outrun its reply.

    :param hooks_file: The bridge's ``hooks.jsonl``.
    :param transcript_path: Claude transcript path.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: ``(hooks cutoff, transcript snapshot end)`` byte offsets; the
        cutoff is ``None`` when there is no hooks file yet.
    """
    hooks_cutoff = hooks_file.stat().st_size if hooks_file.is_file() else None
    return hooks_cutoff, _transcript_end_offset(
        transcript_path, *((transcript_root,) if transcript_root is not None else ())
    )


def _complete_jsonl_end_offset(path: Path, transcript_root: Path | None = None) -> int:
    """
    Return the offset after the last newline-terminated JSONL record.

    :param path: JSONL file path.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: File size when it ends in ``"\\n"``, otherwise the byte
        offset immediately after the previous newline. Returns ``0``
        for missing or refused files or a single partial first record.
    """
    try:
        with (
            path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
        ) as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size == 0:
                return 0
            handle.seek(size - 1)
            if handle.read(1) == b"\n":
                return size
            block_end = size
            while block_end > 0:
                block_start = max(0, block_end - 65_536)
                handle.seek(block_start)
                data = handle.read(block_end - block_start)
                newline_index = data.rfind(b"\n")
                if newline_index >= 0:
                    return block_start + newline_index + 1
                block_end = block_start
    except FileNotFoundError:
        return 0
    except OSError:
        if transcript_root is None:
            raise
        return 0
    return 0


def _jsonl_cursor_fingerprint(
    path: Path,
    byte_offset: int,
    *,
    missing_ok: bool = True,
    transcript_root: Path | None = None,
) -> str | None:
    """
    Hash bytes immediately before a JSONL cursor for stale-cursor checks.

    :param path: JSONL file path.
    :param byte_offset: Cursor byte offset, e.g. ``4096``.
    :param missing_ok: Whether a missing path returns ``None`` instead of raising.
    :param transcript_root: A sandboxed session's transcript root, or ``None``. A
        refused confined read counts as missing.
    :returns: SHA-256 digest for the bytes before the cursor, or
        ``None`` when the file does not exist or the offset is invalid.
    :raises FileNotFoundError: If the path is missing and ``missing_ok`` is false.
    """
    if byte_offset < 0:
        return None
    try:
        with (
            path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
        ) as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if byte_offset > size:
                return None
            sample_start = max(0, byte_offset - _CURSOR_FINGERPRINT_BYTES)
            handle.seek(sample_start)
            sample = handle.read(byte_offset - sample_start)
    except FileNotFoundError:
        if not missing_ok:
            raise
        return None
    except OSError as exc:
        if transcript_root is None:
            raise
        if not missing_ok:
            raise FileNotFoundError(str(path)) from exc
        return None
    payload = byte_offset.to_bytes(8, "big", signed=False) + sample
    return hashlib.sha256(payload).hexdigest()


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    """
    Write JSON to *path* via a same-directory temporary file.

    :param path: Destination JSON file.
    :param payload: JSON-serializable payload.
    :returns: None.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(json.dumps(payload, separators=(",", ":")))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()
