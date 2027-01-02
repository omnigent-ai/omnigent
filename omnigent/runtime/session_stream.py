"""Pure pub-sub in-process live stream for real-time SSE delivery.

This module is a fan-out broadcaster keyed by ``conversation_id``.
Every active call to :func:`subscribe` owns its own bounded mailbox;
:func:`publish` fans events out and retains a bounded per-session replay
window. :func:`subscribe_with_replay` atomically joins that window to the live
tail. A stale cursor falls back to the session snapshot and deduplication by
item id.

This module owns no per-conversation lifecycle. There is no
``register`` / ``unregister`` step: the first ``subscribe`` call
lazily creates a subscriber slot, and the last ``subscribe`` to
exit removes the slot in its ``finally`` block. Replay buffers use a bounded
LRU and need no explicit session cleanup hook.

Producer (workflow thread, sync):
    publish(conversation_id, event)  — thread-safe broadcast
    close(conversation_id)           — broadcasts end-of-stream
                                       to all active subscribers

Consumer (SSE endpoint, async):
    subscribe(conversation_id) -> AsyncIterator  — yields events
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import threading
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import (
    audit_event_logger,
    debug_event,
    debug_sink_enabled,
    sse_event_logger,
    sse_logging_enabled,
)
from omnigent.errors import ErrorImpact, ErrorPhase
from omnigent.native.input_diagnostics import input_attributes
from omnigent.runtime import disconnect_outcome, inflight_text, pending_elicitations

_logger = logging.getLogger(__name__)

# A generous burst allowance that still bounds one stalled subscriber's memory.
_SUBSCRIBER_QUEUE_MAX_EVENTS = 1024
_REPLAY_BUFFER_MAX_EVENTS = 256
_REPLAY_BUFFER_MAX_SESSIONS = 1024

# Sentinel objects that signal terminal subscriber states.
_DONE = object()
_OVERFLOW = object()


class SubscriberOverflowError(RuntimeError):
    """Raised when a subscriber falls behind the bounded live-event queue."""


@dataclass(frozen=True)
class SequencedEvent:
    """An accepted published event with its per-session cursor."""

    event: dict[str, Any]
    seq: int
    generation: int


@dataclass
class _ReplayBuffer:
    generation: int
    last_seq: int = 0
    events: deque[SequencedEvent] = field(
        default_factory=lambda: deque(maxlen=_REPLAY_BUFFER_MAX_EVENTS)
    )


@dataclass(frozen=True)
class ReplaySubscription:
    """An atomically registered stream and its captured replay decision."""

    subscriber: _Subscriber
    replay_events: tuple[SequencedEvent, ...]
    pre_ready_events: tuple[dict[str, Any], ...]
    replay_status: Literal["none", "hit", "miss"]
    stream_epoch: str


_lock = threading.Lock()


@dataclass(eq=False)
class _Subscriber:
    """A bounded mailbox shared by producer threads and one async consumer."""

    loop: asyncio.AbstractEventLoop
    pending: deque[dict[str, Any] | SequencedEvent | object] = field(default_factory=deque)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    notified: bool = False
    overflowed: bool = False
    last_seq: int = 0

    def enqueue(self, item: dict[str, Any] | SequencedEvent | object) -> None:
        """Append under ``_lock``; retain at most one loop wakeup per backlog."""
        if self.overflowed:
            return
        if len(self.pending) >= _SUBSCRIBER_QUEUE_MAX_EVENTS:
            self.pending.clear()
            self.pending.append(_OVERFLOW)
            self.overflowed = True
        else:
            self.pending.append(item)
        if not self.notified:
            self.loop.call_soon_threadsafe(self.ready.set)
            self.notified = True

    async def receive(self) -> dict[str, Any] | SequencedEvent | object:
        """Wait for a producer notification and consume the oldest item."""
        await self.ready.wait()
        with _lock:
            item = self.pending.popleft()
            if not self.pending:
                self.ready.clear()
                self.notified = False
            return item


_subscribers: WorkspaceScopedCache[str, set[_Subscriber]] = WorkspaceScopedCache()
_replay_buffers: WorkspaceScopedCache[str, _ReplayBuffer] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=_REPLAY_BUFFER_MAX_SESSIONS)
)
_next_buffer_generation = 0


def stream_epoch() -> str:
    """Return the process boot epoch used by the stream response header."""
    return inflight_text.stream_epoch()


def _buffer_for_publish(conversation_id: str, initial_seq: int) -> _ReplayBuffer:
    """Get or create a bounded replay buffer while ``_lock`` is held."""
    global _next_buffer_generation
    if conversation_id in _replay_buffers:
        return _replay_buffers[conversation_id]
    _next_buffer_generation += 1
    buffer = _ReplayBuffer(generation=_next_buffer_generation, last_seq=initial_seq)
    _replay_buffers[conversation_id] = buffer
    return buffer


def _register_subscriber(
    conversation_id: str,
    pre_ready_snapshot: Callable[[], Iterable[dict[str, Any]]] | None = None,
) -> tuple[_Subscriber, tuple[dict[str, Any], ...]]:
    """Register a mailbox and inherit its session's current sequence."""
    entry = _Subscriber(asyncio.get_running_loop())
    with _lock:
        active = _subscribers.get(conversation_id)
        buffer = _replay_buffers.get(conversation_id)
        entry.last_seq = max(
            buffer.last_seq if buffer is not None else 0,
            max((subscriber.last_seq for subscriber in active or ()), default=0),
        )
        _subscribers.setdefault(conversation_id, set()).add(entry)
        snapshot = _read_pre_ready_snapshot(conversation_id, pre_ready_snapshot)
    return entry, snapshot


def _read_pre_ready_snapshot(
    conversation_id: str,
    snapshot_hook: Callable[[], Iterable[dict[str, Any]]] | None,
) -> tuple[dict[str, Any], ...]:
    """Capture dedup-sensitive state while publication is excluded by ``_lock``."""
    if snapshot_hook is None:
        return ()
    try:
        return tuple(snapshot_hook())
    except Exception:
        _logger.debug(
            "session_stream pre_ready_snapshot failed for %s", conversation_id, exc_info=True
        )
        return ()


def subscribe_with_replay(
    conversation_id: str,
    *,
    requested: bool,
    cursor_epoch: str | None = None,
    cursor_generation: int | None = None,
    after_seq: int | None = None,
    pre_ready_snapshot: Callable[[], Iterable[dict[str, Any]]] | None = None,
) -> ReplaySubscription:
    """Atomically register a live mailbox and capture its bounded replay slice."""
    entry = _Subscriber(asyncio.get_running_loop())
    with _lock:
        active = _subscribers.get(conversation_id)
        buffer = _replay_buffers.get(conversation_id)
        current_seq = max(
            buffer.last_seq if buffer is not None else 0,
            max((subscriber.last_seq for subscriber in active or ()), default=0),
        )
        entry.last_seq = current_seq
        _subscribers.setdefault(conversation_id, set()).add(entry)
        epoch = inflight_text.stream_epoch()
        replay_events: tuple[SequencedEvent, ...] = ()
        status: Literal["none", "hit", "miss"]
        if not requested:
            status = "none"
        elif (
            cursor_epoch != epoch
            or buffer is None
            or cursor_generation != buffer.generation
            or after_seq is None
            or after_seq > current_seq
        ):
            status = "miss"
        elif after_seq == current_seq:
            status = "hit"
        elif not buffer.events or after_seq < buffer.events[0].seq - 1:
            status = "miss"
        else:
            replay_events = tuple(event for event in buffer.events if event.seq > after_seq)
            status = "hit"
        snapshot = (
            ()
            if status == "hit"
            else _read_pre_ready_snapshot(conversation_id, pre_ready_snapshot)
        )
    return ReplaySubscription(entry, replay_events, snapshot, status, epoch)


def unregister_subscription(conversation_id: str, subscription: ReplaySubscription) -> None:
    """Remove a registered subscriber; safe to call more than once."""
    with _lock:
        subs = _subscribers.get(conversation_id)
        if subs is not None:
            subs.discard(subscription.subscriber)
            if not subs:
                _subscribers.pop(conversation_id, None)


def _schedule_delivery(
    conversation_id: str,
    subscriber: _Subscriber,
    item: dict[str, Any] | SequencedEvent | object,
) -> bool:
    """Schedule one delivery, dropping a slot whose loop has closed."""
    # Re-check membership under the same lock subscribe cleanup uses. A slot
    # removed after the caller's snapshot must not count as a live recipient.
    with _lock:
        subs = _subscribers.get(conversation_id)
        if subs is None or subscriber not in subs:
            return False
        try:
            if subscriber.loop.is_closed():
                raise RuntimeError("subscriber loop is closed")
            subscriber.enqueue(item)
        except RuntimeError:
            subs.discard(subscriber)
            if not subs:
                _subscribers.pop(conversation_id, None)
            return False
        return True


# ── SSE-event debug logging (ZeroBus table and/or local file; see
# omnigent.debug_logging) ─────────────────────────────────────────────────────
# Frequent, low-signal events not worth a debug-log row.
_SSE_SKIP_TYPES = frozenset(
    {"session.terminal.activity", "session.heartbeat", "response.heartbeat"}
)
# Failure events logged at WARNING so the table's level column flags them.
_SSE_WARN_TYPES = frozenset(
    {"response.failed", "response.error", "turn.failed", "response.policy_denied"}
)
# Terminal SSE events → the turn's outcome. Emitted once per turn as a
# first-class ``turn_finished`` audit row (session-scoped), so turn success /
# failure is queryable without inferring it from the raw SSE stream.
_TURN_OUTCOME_BY_EVENT_TYPE = {
    "response.completed": "completed",
    "response.failed": "failed",
    "response.cancelled": "cancelled",
    "response.incomplete": "incomplete",
}
_FAILED_EVENT_SOURCES = ("llm", "execution", "tool", "harness")
# The authoritative progress-impact per turn outcome: this is where "the task
# actually stopped" is known, so it overrides any per-error code default (a
# nominally-transient retry that ultimately failed the turn lands here as
# blocking). ``completed`` carries no impact; ``cancelled`` is a user-initiated
# stop, not lost progress.
_TURN_OUTCOME_IMPACT = {
    "failed": ErrorImpact.BLOCKING,
    "incomplete": ErrorImpact.BLOCKING,
    "cancelled": ErrorImpact.BENIGN,
}
# Top-level event fields safe to log — stable identifiers, closed enums, and
# pure numerics only. Deliberately excludes human/LLM-authored free text
# (``reason`` — PolicyDeniedEvent's deny reason is LLM-generated and can quote
# the content it evaluated — and ``blocked_on``, a free-form "human phrase") and
# ``tool_name`` (author-defined for custom/MCP tools; ``call_id`` still
# correlates a call to its result without naming the tool), alongside the
# content fields dropped in _sse_safe_attributes.
_SSE_SAFE_KEYS = (
    "parent_session_id",
    "child_session_id",
    "agent_id",
    "status",
    "call_id",
    "message_id",
    "phase",
    "stage",
    "attempt",
    "max_attempts",
    "sequence_number",
    "index",
    "final",
    "model",
    "context_tokens",
    "context_window",
    "total_cost_usd",
)


def _sse_usage_attributes(event: dict[str, Any]) -> dict[str, object]:
    """Log numeric spend only, distinguishing response deltas from subtree totals."""
    if event.get("type") == "session.usage":
        by_model = event.get("usage_by_model")
        buckets = list(by_model.values()) if isinstance(by_model, dict) else []
        kind, scope = "cumulative", "session_subtree"
    elif event.get("type") == "response.completed":
        response = event.get("response")
        buckets = [response.get("usage")] if isinstance(response, dict) else []
        kind, scope = "delta", "response"
    else:
        return {}
    attrs: dict[str, Any] = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        values = [bucket.get(key) if isinstance(bucket, dict) else None for bucket in buckets]
        counts = [value for value in values if type(value) is int and value >= 0]
        # A model that reports only cost must not silently count as zero tokens.
        if counts and len(counts) == len(values):
            attrs[key] = sum(counts)
    # Session cost already has a top-level field; response cost is nested.
    if kind == "delta" and buckets and isinstance(buckets[0], dict):
        cost = buckets[0].get("cost_usd")
        if (
            isinstance(cost, (int, float))
            and not isinstance(cost, bool)
            and math.isfinite(cost)
            and cost >= 0
        ):
            attrs["cost_usd"] = cost
    if attrs or (kind == "cumulative" and event.get("total_cost_usd") is not None):
        attrs.update(usage_kind=kind, usage_scope=scope)
    return attrs


def _sse_safe_attributes(event: dict[str, Any]) -> dict[str, object]:
    """Extract only safe identifiers/dimensions from an SSE event.

    A strict whitelist: content and free-text fields (``delta`` text, tool
    ``arguments`` / outputs, message/reasoning ``data``, ``error.message``,
    human/LLM-authored ``reason`` / ``blocked_on``, and ``tool_name``) are never
    read, so no model response or user content reaches the debug table.
    """
    attrs: dict[str, object] = _sse_usage_attributes(event)
    for key in _SSE_SAFE_KEYS:
        value = event.get(key)
        if value is not None and not isinstance(value, (dict, list)):
            attrs[key] = value
    if event.get("type") in ("response.elicitation_request", "response.elicitation_resolved"):
        elicitation_id = event.get("elicitation_id")
        if isinstance(elicitation_id, str) and 0 < len(elicitation_id) <= 256:
            # Caller-defined ids can contain capabilities or text; retain only correlation.
            with contextlib.suppress(UnicodeEncodeError):
                attrs["elicitation_id_sha256"] = hashlib.sha256(
                    elicitation_id.encode("utf-8")
                ).hexdigest()
    if event.get("type") == "session.status":
        count = event.get("background_task_count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            attrs["background_task_count"] = count
    response = event.get("response")
    if isinstance(response, dict) and isinstance(response.get("id"), str):
        attrs["response_id"] = response["id"]
    elif isinstance(event.get("response_id"), str):
        attrs["response_id"] = event["response_id"]
    item = event.get("item")
    if isinstance(item, dict):
        nested_response_id = item.get("response_id")
        if (
            "response_id" not in attrs
            and isinstance(nested_response_id, str)
            and len(nested_response_id) <= 256
        ):
            attrs["response_id"] = nested_response_id
        if isinstance(item.get("id"), str):
            attrs["item_id"] = item["id"]
        if isinstance(item.get("type"), str):
            attrs["item_type"] = item["type"]
        # For error items capture code, level and source (all flat on the item
        # from to_api_dict()) so dashboards can exclude info-level notices from
        # error-rate metrics and group errors by cause and source.
        if item.get("type") == "error":
            if isinstance(item.get("level"), str):
                attrs["item_level"] = item["level"]
            code = item.get("code")
            if isinstance(code, str) and len(code) <= 64:
                attrs["item_code"] = code
            source = item.get("source")
            if isinstance(source, str) and len(source) <= 32:
                attrs["item_source"] = source
    if event.get("type") == "session.input.consumed":
        data = event.get("data")
        if isinstance(data, dict):
            for key in ("item_id", "cleared_pending_id"):
                value = data.get(key)
                if isinstance(value, str) and len(value) <= 256:
                    attrs[key] = value
    attrs.update(input_attributes(event))
    error = event.get("error")
    if not isinstance(error, dict) and isinstance(response, dict):
        error = response.get("error")
    if isinstance(error, dict):
        if error.get("code") is not None:
            attrs["error_code"] = error["code"]
        if error.get("source") is not None:
            attrs["error_source"] = error["source"]
    if event.get("type") == "response.failed" and event.get("source") in _FAILED_EVENT_SOURCES:
        attrs["error_source"] = event["source"]
    return attrs


def _log_sse_event(conversation_id: str, event: dict[str, Any]) -> None:
    """Mirror one emitted SSE event to the debug-log sinks (best-effort).

    No-op unless a sink is enabled (the ZeroBus table, the local file, or both).
    Logs the event name and safe ids only (never content); heartbeats /
    terminal-activity are skipped, and failure events go at WARNING. Never raises
    into :func:`publish`.
    """
    with contextlib.suppress(Exception):
        if not sse_logging_enabled():
            return
        event_type = event.get("type")
        if not isinstance(event_type, str) or event_type in _SSE_SKIP_TYPES:
            return
        level = logging.WARNING if event_type in _SSE_WARN_TYPES else logging.INFO
        extra = debug_event(event_type, session_id=conversation_id)
        extra["attributes"] = _sse_safe_attributes(event)
        sse_event_logger().log(level, "sse %s", event_type, extra=extra)
        # Turn-outcome audit rows are table-only: emit them only when the ZeroBus
        # sink is on, not merely when the file sink is (the audit logger has no
        # handler without the table, so an unguarded call would leak to root).
        if debug_sink_enabled():
            _log_turn_outcome(conversation_id, event_type, event)


def _log_turn_outcome(conversation_id: str, event_type: str, event: dict[str, Any]) -> None:
    """Emit a first-class ``turn_finished`` audit row on a terminal SSE event.

    One row per turn (terminal events fire once), carrying the outcome plus safe
    ids, so turn success/failure rate is a direct query rather than an inference
    over the raw stream. Table-only via the audit logger; caller already gated on
    :func:`debug_sink_enabled` and wrapped in ``suppress``.
    """
    outcome = _TURN_OUTCOME_BY_EVENT_TYPE.get(event_type)
    if outcome is None:
        return
    extra = debug_event("turn_finished", session_id=conversation_id, outcome=outcome)
    attributes = extra["attributes"]
    if isinstance(attributes, dict):
        response = event.get("response")
        if isinstance(response, dict) and isinstance(response.get("id"), str):
            attributes["response_id"] = response["id"]
        error = event.get("error")
        if not isinstance(error, dict) and isinstance(response, dict):
            error = response.get("error")
        if isinstance(error, dict) and error.get("code") is not None:
            attributes["error_code"] = str(error["code"])
        if event_type == "response.failed" and event.get("source") in _FAILED_EVENT_SOURCES:
            attributes["error_source"] = event["source"]
        impact = _TURN_OUTCOME_IMPACT.get(outcome)
        if impact is not None:
            attributes["error_impact"] = impact.value
            # A terminal turn outcome is, by definition, in the turn phase.
            attributes["error_phase"] = ErrorPhase.TURN.value
    level = logging.WARNING if outcome in ("failed", "incomplete") else logging.INFO
    audit_event_logger().log(level, "turn %s", outcome, extra=extra)


def publish(
    conversation_id: str,
    event: dict[str, Any],
    *,
    pending_condition: Callable[[dict[str, Any] | None], bool] | None = None,
) -> int:
    """
    Broadcast an event to every active subscriber of the given
    conversation (called from sync workflow thread). The event
    payload is delivered verbatim to existing subscribers. A per-session
    sequence is kept beside it for SSE cursor framing; it is not added to the
    event payload. Events are retained even when no subscriber is connected.

    Events are buffered even without an active subscriber. The return count
    still reports only live subscriber queues that accepted the event.

    :param conversation_id: The conversation to publish to,
        e.g. ``"conv_abc123"``.
    :param event: The event dict to publish, e.g.
        ``{"type": "response.output_text.delta",
        "delta": "Hello"}``. The ``"type"`` key SHOULD match the
        ``type`` ``Literal`` of one of the variants in
        :data:`omnigent.server.schemas.ServerStreamEvent`;
        the Omnigent route layer validates each emitted dict against
        the union before serializing, so an unmodelled event
        fails loud at the SSE boundary.
    :returns: The number of live subscriber slots where delivery was
        successfully scheduled (``0`` when no one was listening or the
        event was suppressed). A slow subscriber's queue may still overflow
        after dispatch, so a positive count is presence, not delivery.
        Callers that need a live listener — e.g. the browser action bridge —
        use this to fail fast instead of awaiting a response that can never
        arrive; most callers ignore it.
    """
    # Mirror the emitted event to the debug-log sinks (best-effort, no content,
    # no-op unless a sink is enabled). Done first so it captures every event the
    # server produces — including ones with no live subscriber.
    _log_sse_event(conversation_id, event)
    disconnect_outcome.observe_event(conversation_id, event)
    # Keep pending-state observers outside the stream lock; they may schedule
    # follow-up work in other runtime components.
    if pending_condition is None:
        pending_elicitations.record_publish(conversation_id, event)
    elif not pending_elicitations.record_publish(
        conversation_id, event, condition=pending_condition
    ):
        return 0
    with _lock:
        # Snapshot registration shares this lock, so its in-flight text read
        # cannot include an event that is also queued as live.
        live_event = inflight_text.record_publish(conversation_id, event)
        if live_event is None:
            return 0
        subs = _subscribers.get(conversation_id)
        active_seq = max((subscriber.last_seq for subscriber in subs or ()), default=0)
        existing_buffer = _replay_buffers.get(conversation_id)
        buffer = _buffer_for_publish(
            conversation_id,
            max(active_seq, existing_buffer.last_seq if existing_buffer is not None else 0),
        )
        buffer.last_seq += 1
        sequenced_event = SequencedEvent(live_event, buffer.last_seq, buffer.generation)
        buffer.events.append(sequenced_event)
        scheduled = 0
        if subs is not None:
            for subscriber in tuple(subs):
                subscriber.last_seq = buffer.last_seq
                try:
                    if subscriber.loop.is_closed():
                        raise RuntimeError("subscriber loop is closed")
                    subscriber.enqueue(sequenced_event)
                    scheduled += 1
                except RuntimeError:
                    subs.discard(subscriber)
            if not subs:
                _subscribers.pop(conversation_id, None)
        return scheduled


def has_subscribers(conversation_id: str) -> bool:
    """
    Return whether any live subscriber is currently registered for
    the given conversation.

    A false result means no live consumer is connected. The event may still be
    retained for cursor replay, so callers use this only to detect live viewers.

    :param conversation_id: The conversation to check,
        e.g. ``"conv_abc123"``.
    :returns: ``True`` when at least one subscriber slot is registered.
    """
    with _lock:
        return bool(_subscribers.get(conversation_id))


def close(conversation_id: str) -> None:
    """
    Broadcast an end-of-stream sentinel to every active subscriber
    of the given conversation. Subscribers awaiting their queue
    will see the sentinel, exit their async-iteration loop, and
    cleanly tear down their entry. Idempotent and a no-op when no
    subscribers are connected.

    :param conversation_id: The conversation whose subscribers
        should be signalled, e.g. ``"conv_abc123"``.
    """
    with _lock:
        subs = list(_subscribers.get(conversation_id, ()))
    for subscriber in subs:
        _schedule_delivery(conversation_id, subscriber, _DONE)


def shutdown_all() -> None:
    """Signal all active subscribers across every conversation to exit.

    Broadcasts the end-of-stream sentinel to every queued subscriber so
    SSE generators return at their next iteration without waiting for a
    heartbeat timeout or forced task cancellation. Called from the asyncio
    event loop (``ShutdownSignalingServer.shutdown`` in
    ``omnigent.server.graceful_shutdown``) before
    uvicorn's graceful-shutdown wait starts, so streams drain within the
    window rather than being force-cancelled. Sync callers should use
    :func:`close` per-conversation instead.
    """
    with _lock:
        # Shutdown spans every workspace and runs context-free, so sweep the
        # whole backing rather than the current workspace's slice.
        all_subs = [entry for subs in _subscribers.all_values() for entry in subs]
        for subscriber in all_subs:
            with contextlib.suppress(RuntimeError):
                subscriber.enqueue(_DONE)


async def subscribe(
    conversation_id: str,
    *,
    heartbeat_interval_s: float | None = None,
    ready_event: dict[str, Any] | None = None,
    pre_ready_snapshot: Callable[[], Iterable[dict[str, Any]]] | None = None,
    on_subscribed: Callable[[], Awaitable[Iterable[dict[str, Any]]]] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    Subscribe to live events for a conversation.

    Creates a fresh bounded ephemeral mailbox for this subscriber, registers
    it under ``conversation_id``, and yields events as they arrive
    from :func:`publish`. Ends when :func:`close` broadcasts the
    end-of-stream sentinel or when the caller stops iterating
    (e.g. client disconnect cancels the generator). The
    ``finally`` block always unregisters this subscriber slot so
    a stale queue cannot keep accumulating events.

    If the subscriber falls more than
    :data:`_SUBSCRIBER_QUEUE_MAX_EVENTS` events behind, its queued backlog
    is replaced with an overflow signal and this iterator raises
    :class:`SubscriberOverflowError`. HTTP/SSE callers treat that as a
    dropped transport and reconnect through the persisted snapshot rather
    than retaining an unbounded in-memory backlog.

    Live-tail only: events emitted before this call are NOT
    replayed. Multiple concurrent subscribers to the same
    conversation each see every event independently — there is
    no contention between them.

    Must be called from the asyncio event loop that the caller
    intends to iterate on; the sync producer side uses
    ``loop.call_soon_threadsafe`` to wake the consumer across threads. Events
    enter the bounded mailbox before that wakeup is scheduled, so a stalled
    event loop cannot retain an unbounded backlog of callbacks and payloads.

    :param conversation_id: The conversation to subscribe to,
        e.g. ``"conv_abc123"``.
    :param heartbeat_interval_s: When set, yield a synthetic
        ``{"type": "session.heartbeat"}`` dict whenever the queue
        has been idle for this many seconds. Heartbeats are
        generated locally inside this subscriber and never enter
        the publish path, so multiple subscribers each get their
        own independent cadence. ``None`` (default) preserves the
        pure event-driven shape used by harness-internal
        consumers that don't need keepalive.
    :param ready_event: Optional event yielded immediately after
        this subscriber's slot is registered, e.g.
        ``{"type": "session.heartbeat"}``. This gives HTTP/SSE
        clients a subscription acknowledgment before an expensive
        snapshot hook runs, while still registering the live-tail
        queue before any producer can publish a turn event.
    :param pre_ready_snapshot: Optional SYNC hook run once, immediately
        after slot registration and before any ``yield``/``await``. Its
        events are yielded ahead of the live tail. Unlike ``on_subscribed``
        this must be synchronous: it is the only place a dedup-sensitive
        snapshot can be read while still partitioning exactly against the
        live tail, because no ``publish`` can interleave before the first
        suspension. Use it for the in-flight assistant-text replay;
        reading that from ``on_subscribed`` (after ``yield ready_event``)
        double-renders deltas streamed in the gap. Best-effort:
        exceptions are swallowed so a failing snapshot never blocks the
        live tail. ``None`` skips it.
    :param on_subscribed: Optional async hook run once, right after this
        subscriber's slot is registered and before the first live event
        is awaited. Its returned event dicts are yielded as a
        snapshot-on-connect ahead of the live tail. Registering the slot
        first guarantees no delta is dropped between snapshot and tail.
        Best-effort: exceptions are swallowed so a slow/failing snapshot
        never blocks live delivery. ``None`` skips the snapshot.
    :returns: An async iterator of event dicts. Each event is
        yielded verbatim as it was passed to :func:`publish`,
        plus synthetic heartbeat dicts when *heartbeat_interval_s*
        is set.
    :raises SubscriberOverflowError: If this subscriber falls behind the
        bounded event queue.
    """
    entry, snapshot = _register_subscriber(conversation_id, pre_ready_snapshot)
    subscription = ReplaySubscription(entry, (), snapshot, "none", inflight_text.stream_epoch())
    async with contextlib.aclosing(
        iterate_subscription(
            conversation_id,
            subscription,
            heartbeat_interval_s=heartbeat_interval_s,
            ready_event=ready_event,
            on_subscribed=on_subscribed,
        )
    ) as events:
        async for item in events:
            yield item.event if isinstance(item, SequencedEvent) else item


async def iterate_subscription(
    conversation_id: str,
    subscription: ReplaySubscription,
    *,
    heartbeat_interval_s: float | None = None,
    ready_event: dict[str, Any] | None = None,
    on_subscribed: Callable[[], Awaitable[Iterable[dict[str, Any]]]] | None = None,
) -> AsyncGenerator[dict[str, Any] | SequencedEvent, None]:
    """Yield replay, connect snapshots, and live events for a registered stream."""
    entry = subscription.subscriber
    try:
        if ready_event is not None:
            yield ready_event
        for replay_event in subscription.replay_events:
            yield replay_event
        for pre_ready_event in subscription.pre_ready_events:
            yield pre_ready_event
        if on_subscribed is not None:
            try:
                snapshot_events = await on_subscribed()
            except Exception:
                _logger.debug(
                    "session_stream on_subscribed snapshot failed for %s",
                    conversation_id,
                    exc_info=True,
                )
                snapshot_events = ()
            for snapshot_event in snapshot_events:
                yield snapshot_event
        while True:
            if heartbeat_interval_s is None:
                item = await entry.receive()
            else:
                try:
                    item = await asyncio.wait_for(entry.receive(), timeout=heartbeat_interval_s)
                except TimeoutError:
                    yield {"type": "session.heartbeat"}
                    continue
            if item is _DONE:
                return
            if item is _OVERFLOW:
                raise SubscriberOverflowError(
                    f"session stream subscriber for {conversation_id!r} "
                    f"exceeded {_SUBSCRIBER_QUEUE_MAX_EVENTS} queued events"
                )
            assert isinstance(item, (dict, SequencedEvent))
            yield item
    finally:
        unregister_subscription(conversation_id, subscription)
