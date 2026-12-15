"""Pure pub-sub in-process live stream for real-time SSE delivery.

This module is a fan-out broadcaster keyed by ``conversation_id``.
Every active call to :func:`subscribe` owns its own bounded ephemeral
mailbox; :func:`publish` fans the event out to all mailboxes
currently subscribed to that conversation_id. A subscriber that falls
behind past the bound is disconnected so it can recover through the
snapshot + live-tail reconnect contract. Events emitted before any
subscriber is connected are LOST — there is no buffer and no replay.
Clients that need to recover state across a disconnect fetch
``GET /v1/sessions/{id}`` for the persisted history and dedupe by item id.

This module owns no per-conversation lifecycle. There is no
``register`` / ``unregister`` step: the first ``subscribe`` call
lazily creates a subscriber slot, and the last ``subscribe`` to
exit removes the slot in its ``finally`` block.

Stream positions
----------------
Each conversation's subscribers share a *topic*: a random token
minted with its first subscriber, plus a count of the events
published to them. Every event takes the next number, so its
position is ``"<token>-<seq>"``, and a subscriber's first events
carry the position it joined at. Positions compare only within one
token, and a topic lives exactly as long as it has a subscriber.
So a client holding a stream that has delivered through position
``p`` can open a second stream, read the position that stream
joined at, and know nothing fell between the two when the tokens
match and ``p`` reaches it. Event types the stream route may
withhold from some viewers (:data:`VIEWER_SCOPED_EVENT_TYPES`) take
no position, so no viewer's sequence has holes.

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
import secrets
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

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

# Sentinel objects that signal terminal subscriber states.
_DONE = object()
_OVERFLOW = object()


class SubscriberOverflowError(RuntimeError):
    """Raised when a subscriber falls behind the bounded live-event queue."""


#: Event types the stream route may withhold from some viewers: it delivers a
#: child-session summary only to viewers who can read that child. They take no
#: stream position, so a viewer who never receives one still sees a gap-free
#: sequence. Each carries the full state it updates, so the copy a client
#: holding two streams of one session can receive twice is harmless.
VIEWER_SCOPED_EVENT_TYPES = frozenset({"session.child_session.updated"})

# Guards the conversation → topic map; never held with a topic lock.
_lock = threading.Lock()

# A mailbox item: an event with its sequence number (``None`` for an event
# without a stream position), or a terminal sentinel.
_Item = tuple[int | None, dict[str, Any]] | object

# ``_Subscriber.pending`` has no item under the ticket it needs next.
_MISSING = object()


@dataclass(eq=False)
class _Topic:
    """
    One conversation's live subscribers, and how many events they have been sent.

    A publisher holds ``lock`` only to number its item and take the subscriber
    set, and delivers into each subscriber's own mailbox after releasing it, so
    the event loop never waits on a broadcast to join, leave or consume. Items
    are numbered in one order for every subscriber, and each consumer takes its
    items in that order, so concurrent broadcasts can't reorder a subscriber's
    stream.

    :param token: Random per topic, so positions from different topics never
        compare: a conversation whose last subscriber left starts a new topic.
    :param lock: Guards ``subscribers``, ``seq``, ``ticket`` and ``closed``.
    :param subscribers: The subscribers' mailboxes. Replaced, never changed in
        place, so a publisher takes it without copying.
    :param seq: Sequence number of the last event sent to them; ``0`` before any.
    :param ticket: Number of the last item handed out, positioned or not,
        including end-of-stream sentinels; ``0`` before any.
    :param closed: Set when the last subscriber left; a closed topic takes no more
        subscribers or events, and is dropped from the map.
    """

    token: str = field(default_factory=lambda: secrets.token_hex(8))
    lock: threading.Lock = field(default_factory=threading.Lock)
    subscribers: frozenset[_Subscriber] = frozenset()
    seq: int = 0
    ticket: int = 0
    closed: bool = False


@dataclass(eq=False)
class _Subscriber:
    """
    A bounded mailbox shared by producer threads and one async consumer.

    :param next_ticket: The topic ticket this consumer takes next: one past the
        topic's ticket when it joined. Every later item reaches the mailbox, but
        concurrent publishers may store them out of order; the consumer still
        takes them in ticket order.
    :param lock: Guards ``pending``, ``next_ticket``, ``notified``, ``overflowed``
        and ``left``. Held only for one store or one take.
    """

    loop: asyncio.AbstractEventLoop
    topic: _Topic
    next_ticket: int = 1
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: dict[int, _Item] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    notified: bool = False
    overflowed: bool = False
    left: bool = False

    def enqueue(self, ticket: int, item: _Item) -> tuple[bool, bool]:
        """
        Store *item* under *ticket*; retain at most one loop wakeup per backlog.

        Past :data:`_SUBSCRIBER_QUEUE_MAX_EVENTS` waiting items, the backlog is
        replaced by one overflow signal, which the consumer takes next.

        :returns: Whether the item was taken (``False`` once the slot has left),
            and whether this store started a backlog, in which case the caller
            calls :meth:`wake`.
        """
        with self.lock:
            if self.left:
                return False, False
            if not self.overflowed:
                if len(self.pending) >= _SUBSCRIBER_QUEUE_MAX_EVENTS:
                    self.pending.clear()
                    self.pending[self.next_ticket] = _OVERFLOW
                    self.overflowed = True
                else:
                    self.pending[ticket] = item
            if self.notified:
                return True, False
            self.notified = True
            return True, True

    def wake(self) -> None:
        """
        Schedule the consumer's wakeup; call it without ``lock`` held.

        A wakeup can lag its store, or come for an item ahead of the one the
        consumer needs next; :meth:`receive` then waits again, and the store of
        the item it needs wakes it.

        :raises RuntimeError: If the subscriber's loop has closed.
        """
        self.loop.call_soon_threadsafe(self.ready.set)

    def leave(self) -> None:
        """Take no more items, and drop the ones waiting."""
        with self.lock:
            self.left = True
            self.pending.clear()

    async def receive(self) -> _Item:
        """Wait for a producer notification and consume the next item in ticket order."""
        while True:
            await self.ready.wait()
            with self.lock:
                item = self.pending.pop(self.next_ticket, _MISSING)
                if item is not _MISSING:
                    self.next_ticket += 1
                if self.next_ticket not in self.pending:
                    # The next store sees ``notified`` cleared and wakes us.
                    self.ready.clear()
                    self.notified = False
            if item is not _MISSING:
                return item


_subscribers: WorkspaceScopedCache[str, _Topic] = WorkspaceScopedCache()


def _discard(topic: _Topic, subscriber: _Subscriber) -> None:
    """Drop a slot; the topic's last one retires it. Takes ``topic.lock``."""
    with topic.lock:
        if subscriber in topic.subscribers:
            topic.subscribers = topic.subscribers - {subscriber}
            if not topic.subscribers:
                topic.closed = True
    subscriber.leave()


def _claim(
    topic: _Topic, *, positioned: bool
) -> tuple[int, int | None, frozenset[_Subscriber]] | None:
    """
    Number the next item for *topic*'s subscribers, under ``topic.lock``.

    :param positioned: Whether the item takes the next stream position.
    :returns: Its ticket, its sequence number (``None`` when not positioned) and
        the subscribers to deliver it to; ``None`` when the topic has retired.
    """
    with topic.lock:
        if topic.closed:
            return None
        topic.ticket += 1
        seq: int | None = None
        if positioned:
            topic.seq += 1
            seq = topic.seq
        return topic.ticket, seq, topic.subscribers


def _deliver(topic: _Topic, subscribers: Iterable[_Subscriber], ticket: int, item: _Item) -> int:
    """
    Store one numbered item in each mailbox and wake its consumer; hold no topic lock.

    A slot whose loop has closed is dropped.

    :returns: How many slots took the item: not ones that left after the
        item was numbered, nor ones whose loop has closed.
    """
    delivered = 0
    for subscriber in subscribers:
        if subscriber.loop.is_closed():
            _discard(topic, subscriber)
            continue
        taken, wake = subscriber.enqueue(ticket, item)
        if not taken:
            continue
        if wake:
            try:
                subscriber.wake()
            except RuntimeError:
                _discard(topic, subscriber)
                continue
        delivered += 1
    return delivered


def _drop_if_closed(conversation_id: str, topic: _Topic) -> None:
    """Remove *topic* from the map once its last subscriber is gone."""
    if not topic.closed:
        return
    with _lock:
        if _subscribers.get(conversation_id) is topic:
            _subscribers.pop(conversation_id, None)


def _current_topic(conversation_id: str) -> _Topic | None:
    """The conversation's topic, or ``None`` when nothing is subscribed."""
    with _lock:
        return _subscribers.get(conversation_id)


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


def publish(conversation_id: str, event: dict[str, Any]) -> int:
    """
    Broadcast an event to every active subscriber of the given
    conversation (called from sync workflow thread). The event
    payload is delivered verbatim; its stream position (see the
    module docstring) travels beside it, never inside it. Events
    emitted while no subscriber is connected are dropped silently;
    reconnecting clients use the snapshot endpoint, not replay.

    No-op when ``_subscribers`` has no entry for this
    ``conversation_id`` (typical between turns when nothing is
    listening).

    The event's position is assigned, and its subscribers taken, in one short
    hold of the conversation's own lock, the lock a new subscriber registers
    under; it is delivered after that lock is released. So each subscriber
    receives a conversation's events in position order, and every event after
    the position a subscriber joined at reaches it.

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
    :returns: The number of subscriber slots where delivery was
        successfully scheduled (``0`` when nothing was listening or the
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
    # Track reconnect state and centrally suppress or rewrite native deltas
    # before they reach subscribers.
    live_event = inflight_text.record_publish(conversation_id, event)
    # Side-channel: keep the cross-session pending-elicitations
    # index in step with the SSE stream. Only acts on
    # ``response.elicitation_request`` events; every other event
    # type is a single dict lookup and a return. A suppressed event is
    # always a text delta, never an elicitation, so this still runs.
    pending_elicitations.record_publish(conversation_id, event)
    if live_event is None:
        return 0
    positioned = live_event.get("type") not in VIEWER_SCOPED_EVENT_TYPES
    while (topic := _current_topic(conversation_id)) is not None:
        claimed = _claim(topic, positioned=positioned)
        if claimed is None:
            # The topic's last subscriber left after the lookup; a new
            # subscriber may have started the next one.
            _drop_if_closed(conversation_id, topic)
            continue
        ticket, seq, subscribers = claimed
        scheduled = _deliver(topic, subscribers, ticket, (seq, live_event))
        _drop_if_closed(conversation_id, topic)
        return scheduled
    return 0


def has_subscribers(conversation_id: str) -> bool:
    """
    Return whether any live subscriber is currently registered for
    the given conversation.

    Because this stream has no buffer and no replay, an event
    published while this returns ``False`` is lost — callers can use
    that to fail fast instead of awaiting a response that can never
    arrive (e.g. a browser action dispatched to a session no renderer
    is watching).

    :param conversation_id: The conversation to check,
        e.g. ``"conv_abc123"``.
    :returns: ``True`` when at least one subscriber slot is registered.
    """
    topic = _current_topic(conversation_id)
    if topic is None:
        return False
    with topic.lock:
        return bool(topic.subscribers)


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
    topic = _current_topic(conversation_id)
    if topic is None:
        return
    claimed = _claim(topic, positioned=False)
    if claimed is not None:
        ticket, _, subscribers = claimed
        _deliver(topic, subscribers, ticket, _DONE)
    _drop_if_closed(conversation_id, topic)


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
        topics = list(_subscribers.all_values())
    for topic in topics:
        claimed = _claim(topic, positioned=False)
        if claimed is None:
            continue
        ticket, _, subscribers = claimed
        for subscriber in subscribers:
            if subscriber.enqueue(ticket, _DONE)[1]:
                with contextlib.suppress(RuntimeError):
                    subscriber.wake()


@dataclass
class StreamPosition:
    """
    Where the event a subscription just yielded sits in its conversation's stream.

    Pass one to :func:`subscribe` to have it updated before each yield (see the
    module docstring). ``token`` is set when the subscriber joins. ``seq`` is the
    event's sequence number: the joining one for the ready event and the pre-ready
    snapshot, and ``None`` for an event without a position (a heartbeat, the
    ``on_subscribed`` snapshot, or one of :data:`VIEWER_SCOPED_EVENT_TYPES`).
    """

    token: str | None = None
    seq: int | None = None

    def wire(self) -> str | None:
        """The SSE ``id:`` form, e.g. ``"9f86d081884c7d65-42"``, or ``None`` without a position."""
        if self.token is None or self.seq is None:
            return None
        return f"{self.token}-{self.seq}"


async def subscribe(
    conversation_id: str,
    *,
    heartbeat_interval_s: float | None = None,
    ready_event: dict[str, Any] | None = None,
    pre_ready_snapshot: Callable[[], Iterable[dict[str, Any]]] | None = None,
    on_subscribed: Callable[[], Awaitable[Iterable[dict[str, Any]]]] | None = None,
    position: StreamPosition | None = None,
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
    :param position: Updated with each yielded event's stream position just
        before it is yielded; ``None`` (default) skips that bookkeeping.
    :returns: An async iterator of event dicts. Each event is
        yielded verbatim as it was passed to :func:`publish`,
        plus synthetic heartbeat dicts when *heartbeat_interval_s*
        is set.
    :raises SubscriberOverflowError: If this subscriber falls behind the
        bounded event queue.
    """
    entry, joined_seq = _join(conversation_id, asyncio.get_running_loop())
    if position is not None:
        position.token = entry.topic.token
    # Read the pre-ready snapshot synchronously here — after slot
    # registration, before the ``yield`` below suspends. On the Omnigent event
    # loop (where the relay calls ``publish``) nothing runs in between, so
    # the snapshot and the live tail partition exactly: deltas before this
    # point are in the snapshot, deltas after are on ``queue``. Reading it
    # after ``yield ready_event`` instead lets the relay publish deltas
    # into BOTH, which render twice.
    try:
        pre_ready_events: list[dict[str, Any]] = (
            list(pre_ready_snapshot()) if pre_ready_snapshot is not None else []
        )
    except Exception:
        _logger.debug(
            "session_stream pre_ready_snapshot failed for %s",
            conversation_id,
            exc_info=True,
        )
        pre_ready_events = []
    try:
        # The ready event and the pre-ready snapshot describe the stream as of
        # joining, so they carry that position.
        if position is not None:
            position.seq = joined_seq
        if ready_event is not None:
            yield ready_event
        for pre_ready_event in pre_ready_events:
            yield pre_ready_event
        if on_subscribed is not None:
            # Gather the snapshot AFTER the slot is registered (above) so a
            # delta published during the gather lands on ``queue`` and is
            # yielded by the loop below — no missed events between snapshot
            # and live tail (the broker has no buffer). Best-effort: a
            # failing/slow hook must not block the live tail.
            try:
                snapshot_events = await on_subscribed()
            except Exception:
                _logger.debug(
                    "session_stream on_subscribed snapshot failed for %s",
                    conversation_id,
                    exc_info=True,
                )
                snapshot_events = ()
            # Gathered after joining, so not pinned to one position.
            if position is not None:
                position.seq = None
            for snapshot_event in snapshot_events:
                yield snapshot_event
        while True:
            if heartbeat_interval_s is None:
                item = await entry.receive()
            else:
                try:
                    item = await asyncio.wait_for(entry.receive(), timeout=heartbeat_interval_s)
                except TimeoutError:
                    # Queue was idle past the heartbeat deadline. Emit
                    # a synthetic keepalive. Its wire bytes give the
                    # server's disconnect detection and the client's
                    # SSE read-timeout something to fire against if
                    # the socket has gone half-open (e.g. after a
                    # laptop sleep).
                    if position is not None:
                        position.seq = None
                    yield {"type": "session.heartbeat"}
                    continue
            if item is _DONE:
                return
            if item is _OVERFLOW:
                raise SubscriberOverflowError(
                    f"session stream subscriber for {conversation_id!r} "
                    f"exceeded {_SUBSCRIBER_QUEUE_MAX_EVENTS} queued events"
                )
            assert isinstance(item, tuple)
            seq, event = item
            if position is not None:
                position.seq = seq
            yield event
    finally:
        _leave(conversation_id, entry)


def _join(conversation_id: str, loop: asyncio.AbstractEventLoop) -> tuple[_Subscriber, int]:
    """Register a new mailbox on the conversation's topic; return it and the joining seq."""
    while True:
        with _lock:
            topic = _subscribers.get(conversation_id)
            # ``closed`` is only ever set, so a stale ``False`` is caught below.
            if topic is None or topic.closed:
                topic = _Topic()
                _subscribers[conversation_id] = topic
        with topic.lock:
            if not topic.closed:
                entry = _Subscriber(loop, topic, next_ticket=topic.ticket + 1)
                topic.subscribers = topic.subscribers | {entry}
                return entry, topic.seq


def _leave(conversation_id: str, entry: _Subscriber) -> None:
    """Unregister a mailbox; the conversation's last one retires its topic."""
    topic = entry.topic
    _discard(topic, entry)
    _drop_if_closed(conversation_id, topic)
