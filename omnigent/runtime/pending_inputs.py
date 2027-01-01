"""In-process index of un-consumed web-composer user messages.

Backs the optimistic "queued message" bubble for native-terminal
sessions (claude-native / codex-native) so it survives a client
re-bind. Ordinary native sends are forwarded into the vendor TUI before
the transcript forwarder mirrors them as history (see
``_dispatch_session_event_to_runner``). This index retains their pending
bubbles until that round-trip completes. Managed-startup inputs are also
saved in the conversation store; after restart, the server restores their
receipt matching here without submitting them again.

This index closes that window with the same shape the codebase already
uses for transient recovery state (:mod:`pending_elicitations`,
:mod:`inflight_text`):

* populated by the route layer on a native web message POST (via
  :func:`record`, before the runner forward), so the message is known
  server-side immediately;
* replayed into the cold-load snapshot (``GET /v1/sessions/{id}``) via
  :func:`snapshot_for`, so a (re)connecting client re-hydrates the
  bubble instead of showing nothing;
* drained when the transcript forwarder persists the matching user
  message (via :func:`resolve_matching_text`, falling back to
  :func:`resolve_oldest`), so the now-committed item doesn't
  double-render alongside a stale pending entry.

Unlike :mod:`pending_elicitations` / :mod:`inflight_text`, this index
is NOT populated through the :func:`session_stream.publish` chokepoint:
recording needs to return the new entry id to the POST handler (so the
sender can adopt it and dedupe cleanly), and draining needs to run at
the persist site so the ``session.input.consumed`` event can carry the
cleared id. Both are caller-driven, so the access is explicit.

Draining matches the mirrored text to its entry first and falls back to
FIFO order (oldest first). Native gives no id channel back through the
TUI to correlate the forwarded POST with the mirrored transcript item.
Position alone is not safe either: a pasted message the TUI never
recorded (a host that died mid-paste, a hook that failed closed) leaves
its entry at the head of the queue, and every later message would then
drain the wrong entry — the receipt names the previous message, clients
settle the wrong bubble, and the new message renders twice. So the
persist site drains the oldest entry whose text equals the mirror
(whitespace collapsed; for a message with attachments, the executor's
generated marker lines — one per file block — are dropped from the mirror
first) and reports the older entries it skipped, which the caller
persists as undelivered. Two queued messages with identical text drain in
queue order: text alone cannot tell them apart, so if the older one was
lost the receipt names it and the later one is surfaced as undelivered
at the next match — the only ambiguity this scheme accepts. When
no entry matches — the transcript may still reformat text in ways not
normalized here — the oldest entry is drained, as before, and every entry
still queued is marked uncertain (:func:`mark_uncertain`): the drained
receipt may really have belonged to one of them, so a later match that
jumps over them drains them quietly instead of recording them as
undelivered.

A message the person cancelled with Stop before the agent recorded it would
otherwise be recorded as undelivered at the next match. The interrupt route
flags every entry queued at that moment (:func:`mark_interrupted`): a later
match that jumps over one drains it quietly like an uncertain entry, and it
no longer counts as pending or replays in the snapshot. A mirror carrying its
own text still drains it normally, since the agent did record it after all,
unless a live entry has the same text (a resend after Stop): that one takes
the mirror. The positional drain (:func:`resolve_oldest`) never picks one.

The one imperfect case is interleaving a web-composer message with a
message typed directly in the TUI: the TUI message (which has no pending
entry and matches none) drains the oldest web entry, so that web bubble
briefly disappears and reappears once it persists. It self-heals; the
committed bubble always renders the just-persisted content regardless.

Limitations (identical to :mod:`pending_elicitations`):

* In-memory only; multi-replica Omnigent deploys would each see their own
  slice. Session events are already process-affine (``session_stream``
  is in-process with no replay, and a session's runner relay + SSE
  subscribers live on one process), so this rides the same affinity.
* Ordinary native entries do not survive a server restart. Durable startup
  entries are restored from conversation items when a transcript arrives.
* At most :data:`_MAX_ENTRIES_PER_CONVERSATION` unheld entries per
  conversation; :func:`record` evicts the oldest unheld entries beyond that
  and never the entry it just recorded. Entries a persist in progress has
  drained with ``hold=True`` keep their slot until :func:`release` (it
  landed) or :func:`restore` (it did not) settles them, so a queue that
  refills during the persist can never discard the entries a failed append
  has to put back; they are a transient overlay of at most one drain, so
  the queue never exceeds twice the cap. A drain reports at most a cap's
  worth of skipped entries, so the persist site's append stays bounded
  even right after a rolled-back drain left the queue over the cap.
* An image-only message has no text to match, so it drains by position;
  behind a stale head
  entry its image can land on the wrong message. This is the positional
  behavior that predates text matching, kept as a known limitation.

A forwarded message the vendor TUI never accepts (runner crash, dropped
keystrokes) is never persisted, so no mirror drains its entry. The next
text-matched mirror skips it (see :func:`resolve_matching_text`) and the
persist site records it as undelivered; :data:`_TTL_S` bounds a ghost no
later message follows: stale entries are evicted lazily on the next
:func:`record` / :func:`snapshot_for` / :func:`resolve_oldest` for the
same conversation.

Forwarded shell commands can wait behind a native turn longer than the TTL.
Their identities remain matchable under the queue cap, but their active pending
lease still expires. Failure, rejection, or cancellation retires its shell input.
"""

from __future__ import annotations

import copy
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.conversation import message_label
from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN
from omnigent.native.input_diagnostics import input_attributes, log_input_event
from omnigent.runtime.project_instructions_notice import is_command_text

# Active pending work expires after ten minutes. Forwarded shell correlation
# survives that lease under the per-conversation cap for delayed mirrors.
_TTL_S: float = 600.0

# Hard cap on unheld queued entries per conversation, enforced by
# :func:`record`: the oldest unheld entries are evicted when a new one would
# exceed it (never the new one itself). Bounds the snapshot replay and the
# persist site's append (each skipped entry becomes two rows). Far above any
# real queue: nobody sends this many messages within the TTL with none echoed
# back.
_MAX_ENTRIES_PER_CONVERSATION = 64
_MAX_DISPATCH_COMMAND_BLOCKS = 16
_MAX_DISPATCH_COMMAND_TEXT_LENGTH = 4096

# One attachment reference line a native executor prepends to a pasted message
# ("[Attached: /tmp/x.png]", "[Attached file: …]", "[Attachment x could not be
# loaded]"), anchored to the start of the text. The matcher removes exactly as
# many of these as the queued message has file blocks, so a marker-like phrase
# the person typed is never mistaken for a generated one.
_ONE_LEADING_ATTACHMENT_MARKER_RE = re.compile(rf"^\s*(?:{ATTACHMENT_MARKER_STRIP_PATTERN})\s*")
_ATTACHMENT_BLOCK_TYPES = frozenset({"input_image", "input_file"})

NativeInputCauseClass = Literal[
    "rejected_before_handoff",
    "rejected_by_native",
    "accepted_missing_native_record",
    "reconciliation_ambiguity",
    "interrupted_or_lifecycle",
    "unknown",
]
NativeInputDeliveryStage = Literal[
    "server_queued",
    "forward_requested",
    "forward_accepted",
    "native_turn_started",
    "native_turn_accepted",
    "native_turn_completed",
    "native_turn_failed",
    "native_turn_cancelled",
    "native_turn_incomplete",
    "rejected_before_handoff",
    "unknown",
]

_CAUSE_CLASSES = frozenset(
    {
        "rejected_before_handoff",
        "rejected_by_native",
        "accepted_missing_native_record",
        "reconciliation_ambiguity",
        "interrupted_or_lifecycle",
        "unknown",
    }
)
_DELIVERY_STAGES = frozenset(
    {
        "server_queued",
        "forward_requested",
        "forward_accepted",
        "native_turn_started",
        "native_turn_accepted",
        "native_turn_completed",
        "native_turn_failed",
        "native_turn_cancelled",
        "native_turn_incomplete",
        "rejected_before_handoff",
        "unknown",
    }
)
# Stages at which the native agent has accepted an input into a turn. A started
# runner turn may still be waiting to deliver it (startup, a running shell command).
_HANDED_OFF_STAGES = frozenset({"native_turn_accepted", "native_turn_completed"})
_DISPOSITION_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_DISPOSITION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,256}")


def _now() -> float:
    """
    Return the current monotonic clock reading for TTL bookkeeping.

    Indirection point (not ``time.monotonic`` directly) so tests can
    advance the clock to exercise stale-entry eviction without a real
    sleep, and so the :class:`_Entry` default factory resolves the
    patched function at call time rather than binding the original.

    :returns: ``time.monotonic()`` seconds.
    """
    return time.monotonic()


@dataclass
class DrainedInput:
    """
    The pending entry drained by :func:`resolve_oldest`.

    :param pending_id: The drained entry's id, e.g. ``"pending_a1b2c3"``
        — echoed to clients as ``cleared_pending_id`` so they drop the
        matching optimistic bubble by id.
    :param content: The drained entry's message content blocks, e.g.
        ``[{"type": "input_image", "file_id": "file_x", "filename":
        "a.png"}, {"type": "input_text", "text": "hi"}]``. The caller
        merges the file blocks into the durably-persisted item, since
        the native transcript round-trip is text-only and would
        otherwise drop the image from history.
    :param created_by: Authenticated identity of the user who posted
        the message, e.g. ``"alice@example.com"``. ``None`` when the
        entry was recorded before this field was introduced or when
        the posting actor was unknown. Applied to the persisted item
        so ``session.input.consumed`` carries the correct author on
        all clients (including collaborators who never saw the
        optimistic bubble).
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run; ``None`` for typed input.
    :param interrupted: Whether the person interrupted the turn while this
        entry was queued. Preserved when the entry is restored so it remains
        hidden and settles quietly as an uncertain entry.
    :param uncertain: Whether a positional drain may already have mirrored
        this entry. Restore must preserve that evidence even after eviction.
    """

    pending_id: str
    content: list[dict[str, Any]]
    created_by: str | None = None
    origin: str | None = None
    stable_id: str | None = None
    background_titles_enabled: bool = True
    interrupted: bool = False
    # Reconstructed entries without original delivery metadata must remain unknown.
    input_enqueued_at_ms: int | None = None
    delivery_attempt_id: str | None = None
    last_delivery_stage: str = "unknown"
    cause_class: NativeInputCauseClass | None = None
    reason_code: str | None = None
    native_turn_id: str | None = None
    lifecycle_response_id: str | None = None
    notice_token: str | None = None
    uncertain: bool = False
    created_at: float | None = None
    recorded_at: float | None = None
    delivery_held_at: float | None = None
    retired: bool = False
    # Submit-time context kept so a later miss can say what the input arrived behind.
    predecessor_gap_ms: int | None = None
    queued_behind: int = 0
    state_at_submit: str | None = None
    text_neutralized: bool | None = False


@dataclass
class MatchedDrain:
    """
    Result from draining pending inputs up to a text-matched entry.

    :param matched: The entry whose text the mirror carried, or ``None``.
    :param skipped: Older entries the match jumped over that are known to be
        lost: no mirror of theirs can still arrive, so the caller records them
        as undelivered.
    :param uncertain: Older entries the match jumped over that are not known to
        be lost, so they are drained without being declared undelivered. Either
        they were queued when an unmatched mirror drained by position (that
        mirror may have been theirs, see :func:`mark_uncertain`), or the person
        interrupted the turn while they were queued and cancelled them (see
        :func:`mark_interrupted`).
    """

    matched: DrainedInput | None
    skipped: list[DrainedInput]
    uncertain: list[DrainedInput] = field(default_factory=list)
    match_method: str | None = None


@dataclass
class _Entry:
    """
    One un-consumed web-composer user message.

    :param pending_id: Index-assigned id for this entry, e.g.
        ``"pending_a1b2c3"``. Returned by :func:`record`, surfaced in
        :func:`snapshot_for`, and echoed back as the cleared id by
        :func:`resolve_oldest` so the client can drop the bubble by
        id.
    :param content: The message content blocks exactly as POSTed, e.g.
        ``[{"type": "input_text", "text": "hi"}]`` (file blocks carry
        real ``file_id``s, since the client uploads before POSTing).
        Replayed verbatim into the snapshot.
    :param created_by: Authenticated identity of the posting actor,
        e.g. ``"alice@example.com"``. ``None`` when unknown. Persisted
        through to the committed item so ``session.input.consumed``
        carries the correct author on all clients.
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run. Restored onto the committed item like ``created_by``.
    :param created_at: ``time.monotonic()`` start of the retention lease, used
        for TTL eviction and snapshot visibility. Runner hold reports and
        heartbeats renew it.
    :param recorded_at: ``time.monotonic()`` timestamp of the original record,
        never renewed. The request-phase policy dedup counts from it or a later hold.
    :param delivery_held_at: ``time.monotonic()`` timestamp of the runner's
        latest report that it still holds this input before handing it to the
        agent, e.g. while Codex is starting. ``None`` when it never reported one.
    :param held: ``True`` while a persist in progress has drained this entry
        with ``hold=True``: it keeps its slot and order, other drains skip
        it, and cap eviction leaves it alone until :func:`restore` (the
        persist did not land) or :func:`release` (it did) settles it.
    :param uncertain: ``True`` once an unmatched mirror drained by position
        while this entry was queued. That mirror may have been this entry's
        own, so a later match that jumps over it must not call it undelivered.
    :param interrupted: ``True`` once the person interrupted the session's turn
        while this entry was queued, so they cancelled it. It stops counting as
        pending, is left out of the snapshot, and a later match that jumps over
        it must not call it undelivered. A mirror of its own text still drains
        it normally: the agent did record it.
    """

    pending_id: str
    content: list[dict[str, Any]]
    created_by: str | None = None
    origin: str | None = None
    stable_id: str | None = None
    background_titles_enabled: bool = True
    # Lambda (not ``_now`` directly) so a monkeypatched ``_now`` is
    # resolved at construction time rather than bound at class def.
    created_at: float = field(default_factory=lambda: _now())
    recorded_at: float = field(default_factory=lambda: _now())
    held: bool = False
    uncertain: bool = False
    interrupted: bool = False
    input_enqueued_at_ms: int | None = field(default_factory=lambda: int(time.time() * 1000))
    delivery_attempt_id: str | None = field(default_factory=lambda: uuid.uuid4().hex)
    last_delivery_stage: str = "server_queued"
    cause_class: NativeInputCauseClass | None = None
    reason_code: str | None = None
    native_turn_id: str | None = None
    lifecycle_response_id: str | None = None
    # Named by a project-instructions block the runner leads this input with; never logged.
    notice_token: str | None = field(default_factory=lambda: new_notice_token())
    # None means the dispatch form was lost across a server restart.
    text_neutralized: bool | None = False
    retired: bool = False
    delivery_held_at: float | None = None
    predecessor_gap_ms: int | None = None
    queued_behind: int = 0
    state_at_submit: str | None = None
    # Comparable text per normalizer, so an echo doesn't renormalize every queued entry.
    comparable_texts: dict[Callable[[str], str] | None, str] = field(
        default_factory=dict, repr=False, compare=False
    )


# Per-conversation mapping conversation_id → {pending_id: entry}. The
# inner dict is insertion-ordered (FIFO), which :func:`resolve_oldest`
# relies on to drain the oldest matching message first. Empty inner
# dicts are popped eagerly so the index doesn't accrete stale keys.
_pending: WorkspaceScopedCache[str, dict[str, _Entry]] = WorkspaceScopedCache()
# Per conversation, entries the cap has dropped while its queue is non-empty.
# Cleared with the queue by :func:`_evict_stale_locked`.
_cap_drops: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Per conversation, when its latest input was recorded (epoch ms). Kept past the queue
# emptying so the next input can tell how soon it followed one already settled.
_last_recorded_ms: WorkspaceScopedCache[str, int] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
_lock = threading.Lock()


def _awaits_shell_mirror(entry: _Entry) -> bool:
    """Expiry cannot recall a shell already queued behind a native turn."""
    return (
        not entry.interrupted
        and bool(_shell_command_text(entry.content))
        and entry.last_delivery_stage
        in {
            "forward_accepted",
            "native_turn_started",
            "native_turn_accepted",
            "native_turn_completed",
            "native_turn_failed",
        }
        and entry.cause_class not in {"rejected_before_handoff", "rejected_by_native"}
    )


def _active_entries(entries: dict[str, _Entry], now: float) -> Iterable[tuple[str, _Entry]]:
    """Exclude correlation-only records from every active-pending reader."""
    return (
        (pending_id, entry)
        for pending_id, entry in entries.items()
        if not entry.retired and now - entry.created_at <= _TTL_S
    )


def _evict_stale_locked(conversation_id: str, now: float) -> None:
    """
    Drop expired entries, except forwarded shells still awaiting their mirror.

    Caller must hold :data:`_lock`. Pops the conversation key entirely
    once its last entry is evicted so :func:`snapshot_for` returns an
    empty list cleanly.

    :param conversation_id: Conversation/session id to sweep,
        e.g. ``"conv_abc123"``.
    :param now: Current ``time.monotonic()`` value to compare against.
    """
    entries = _pending.get(conversation_id)
    if entries is None:
        return
    stale = [
        pid
        for pid, entry in entries.items()
        if now - entry.created_at > _TTL_S and not _awaits_shell_mirror(entry)
    ]
    for pid in stale:
        entries.pop(pid, None)
    if not entries:
        _forget_queue_locked(conversation_id)


def _forget_queue_locked(conversation_id: str) -> None:
    """
    Remove a session's queue key and its drop count together.

    Caller must hold :data:`_lock`. Every path that empties a session's queue
    calls this, so the count never outlives the queue it describes.

    :param conversation_id: Conversation/session id whose queue is empty.
    """
    _pending.pop(conversation_id, None)
    _cap_drops.pop(conversation_id, None)


def make_pending_id(conversation_id: str, stable_id: str | None = None) -> str:
    """Give durable and transient copies of one input the same session-scoped id."""
    identifier = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:pending-input:{conversation_id}:{stable_id}")
        if stable_id is not None
        else uuid.uuid4()
    )
    return f"pending_{identifier.hex}"


def new_notice_token() -> str:
    """Mint the echo token a project-instructions block names for one input."""
    return secrets.token_hex(16)


def record(
    conversation_id: str,
    content: list[dict[str, Any]],
    created_by: str | None = None,
    stable_id: str | None = None,
    *,
    background_titles_enabled: bool = True,
    origin: str | None = None,
    state_at_submit: str | None = None,
    notice_token: str | None = None,
    text_neutralized: bool | None = False,
) -> str:
    """
    Record an un-consumed web-composer user message.

    Called by the route layer for a native-terminal session's web
    message POST, before forwarding to the runner, so the message is
    known server-side immediately and a (re)connecting client can
    replay it via :func:`snapshot_for`. Roll back with :func:`resolve`
    if the forward fails.

    :param conversation_id: Conversation/session id the message was
        posted to, e.g. ``"conv_abc123"``.
    :param content: Message content blocks as POSTed, e.g.
        ``[{"type": "input_text", "text": "hi"}]``.
    :param created_by: Authenticated identity of the posting actor,
        e.g. ``"alice@example.com"``. ``None`` when unknown. Stored
        so :func:`resolve_oldest` can apply it to the persisted item
        and broadcast it via ``session.input.consumed``.
    :param stable_id: Stable 32-char hex id assigned by the web client to this
        logical message submit. When set, the transcript forwarder uses it
        directly as the persisted item's id so the store-level append is
        idempotent across client retries. ``None`` for clients that do not
        send one.
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run, kept so the committed item carries it. A malformed
        one is dropped, as on a stored message.
    :param state_at_submit: What the session was doing when the message was
        queued, e.g. ``"turn_running"``; kept only to explain a later miss.
        The gap and queue depth describe when this process recorded the entry, so
        an input rebuilt after a restart reports its rebuild time, and the history
        is process-local.
    :param notice_token: The echo token a saved input was issued, kept across a
        server restart; ``None`` mints a new one.
    :param text_neutralized: Whether dispatch neutralized the text; ``None`` when unknown.
    :returns: The index-assigned pending id, e.g. ``"pending_a1b2c3"``.

    Beyond :data:`_MAX_ENTRIES_PER_CONVERSATION` unheld entries the oldest
    unheld one is evicted (never this new one), so the queue (and everything
    sized by it) stays bounded without touching entries a persist in progress
    must be able to put back.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        # If a live entry already carries this stable_id, return its pending_id
        # without creating a new entry — the runner already received this message
        # and re-dispatching it would duplicate the turn.
        if stable_id is not None:
            for existing in _pending.get(conversation_id, {}).values():
                if existing.stable_id == stable_id:
                    return existing.pending_id
        pending_id = make_pending_id(conversation_id, stable_id)
        recorded_ms = int(time.time() * 1000)
        previous_ms = _last_recorded_ms.get(conversation_id)
        _last_recorded_ms[conversation_id] = recorded_ms
        entry = _Entry(
            pending_id=pending_id,
            content=copy.deepcopy(content),
            created_by=created_by,
            # The mirror copies this onto the stored message past its validator.
            origin=message_label(origin),
            stable_id=stable_id,
            background_titles_enabled=background_titles_enabled,
            input_enqueued_at_ms=recorded_ms,
            predecessor_gap_ms=(
                max(0, recorded_ms - previous_ms) if previous_ms is not None else None
            ),
            # Interrupted entries stay for reconciliation but are no longer waiting.
            queued_behind=sum(
                1
                for _, queued in _active_entries(_pending.get(conversation_id, {}), _now())
                if not queued.interrupted
            ),
            state_at_submit=state_at_submit,
            notice_token=notice_token or new_notice_token(),
            text_neutralized=text_neutralized,
        )
        entries = _pending.setdefault(conversation_id, {})
        entries[pending_id] = entry
        _evict_beyond_cap(entries, conversation_id)
    return pending_id


def _evict_beyond_cap(entries: dict[str, _Entry], conversation_id: str) -> None:
    """
    Drop the oldest unheld entries until at most the cap remain unheld.

    Caller must hold :data:`_lock`. Insertion order is age order, so the first
    unheld keys go first and the entry just recorded (the newest) is never the
    victim, even when every other entry is held. Held entries belong to a
    persist in progress and keep their slot: discarding one would break the
    rollback that puts it back. They are a transient overlay of at most one
    persist's drain, so the queue never exceeds twice the cap. Each drop is
    counted for the session.

    :param entries: One conversation's ``{pending_id: entry}`` map.
    :param conversation_id: The conversation the entries belong to.
    """
    unheld = [pid for pid, entry in entries.items() if not entry.held]
    excess = len(unheld) - _MAX_ENTRIES_PER_CONVERSATION
    if excess <= 0:
        return
    for pending_id in unheld[:excess]:
        entries.pop(pending_id, None)
    _cap_drops[conversation_id] = _cap_drops.get(conversation_id, 0) + excess


def dropped_count(conversation_id: str) -> int:
    """
    Return how many of the session's waiting messages the cap has dropped.

    Counts from this process only. The count is cleared once the session's
    queue empties, so it describes the messages still waiting alongside it.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        return _cap_drops.get(conversation_id, 0)


def pending_id_for_stable_id(conversation_id: str, stable_id: str) -> str | None:
    """
    Return a recorded pending id, including retained shell correlation.

    Called by the native message route before it records a send. A stable id
    that is already queued is a client retry of a message the runner already
    received (the first response was lost in flight); forwarding it again
    would run the prompt twice, so the route answers with the queued entry.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param stable_id: The client's stable 32-char hex message id.
    :returns: The matching entry's pending id, or ``None`` when the message
        is not queued (never sent, already mirrored, or settled after a failure).
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        for entry in _pending.get(conversation_id, {}).values():
            if entry.stable_id == stable_id:
                return entry.pending_id
    return None


def delivery_attributes(entry: DrainedInput | _Entry) -> dict[str, object]:
    """Return correlation and age without exposing the queued content or author."""
    attrs: dict[str, object] = dict(
        input_attributes(
            {
                "input_stable_id": entry.stable_id,
                "pending_id": entry.pending_id,
                "delivery_attempt_id": entry.delivery_attempt_id,
                "input_enqueued_at_ms": entry.input_enqueued_at_ms,
            }
        )
    )
    attrs["last_delivery_stage"] = entry.last_delivery_stage
    for key in ("cause_class", "reason_code", "native_turn_id", "lifecycle_response_id"):
        value = getattr(entry, key)
        if value is not None:
            attrs[key] = value
    if entry.input_enqueued_at_ms is not None:
        attrs["pending_age_ms"] = max(0, int(time.time() * 1000) - entry.input_enqueued_at_ms)
    return attrs


def submit_context_attributes(entry: DrainedInput | _Entry) -> dict[str, object]:
    """Return what the input arrived behind: the gap since the previous one, queue depth, state."""
    attrs: dict[str, object] = {
        "queued_behind": entry.queued_behind,
        "state_at_submit": entry.state_at_submit or "unknown",
    }
    if entry.predecessor_gap_ms is not None:
        attrs["predecessor_gap_ms"] = entry.predecessor_gap_ms
    return attrs


_BACK_TO_BACK_GAP_MS = 10_000
_PRE_START_STAGES = frozenset(
    {"server_queued", "forward_requested", "forward_accepted", "unknown"}
)
_TURN_ENDED_STAGES = frozenset(
    {
        "native_turn_failed",
        "native_turn_cancelled",
        "native_turn_incomplete",
        "rejected_before_handoff",
    }
)


def missing_native_record_attributes(entry: DrainedInput) -> dict[str, object]:
    """
    Explain why a skipped input looks lost, without exposing its content.

    Adds to :func:`delivery_attributes` what separates a back-to-back or startup
    race from a one-off: how soon the input followed the previous one, what the
    session was doing when it was queued, and which confirmation never arrived.

    :param entry: An older entry a text-matched mirror jumped over.
    :returns: Allow-listed attributes for ``log_input_event``.
    """
    attrs = {**delivery_attributes(entry), **submit_context_attributes(entry)}
    gap = entry.predecessor_gap_ms
    if entry.state_at_submit == "startup":
        attrs["trigger"] = "startup"
    elif entry.queued_behind > 0 or (gap is not None and gap < _BACK_TO_BACK_GAP_MS):
        attrs["trigger"] = "back_to_back"
    else:
        attrs["trigger"] = "other"
    if entry.last_delivery_stage in _PRE_START_STAGES:
        attrs["missing_confirmation"] = "turn_start_and_record"
    elif entry.last_delivery_stage in _TURN_ENDED_STAGES:
        attrs["missing_confirmation"] = "record_turn_ended"
    else:
        attrs["missing_confirmation"] = "transcript_record"
    return attrs


def notice_token_for(conversation_id: str, pending_id: str) -> str | None:
    """The echo token a project-instructions block for this queued input names."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return entry.notice_token if entry is not None else None


def has_notice_token(conversation_id: str, token: str) -> bool:
    """Whether *token* is a live queued input's echo token."""
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        return any(
            entry.notice_token == token for entry in _pending.get(conversation_id, {}).values()
        )


def set_text_neutralized(conversation_id: str, pending_id: str, neutralized: bool) -> None:
    """Remember the text form selected for this input's dispatch."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is None:
            return
        if not neutralized:
            entry.text_neutralized = False
            return
        if len(entry.content) > _MAX_DISPATCH_COMMAND_BLOCKS:
            entry.text_neutralized = None
            return
        text_length = 0
        text_block_count = 0
        for block in entry.content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in {"input_text", "text", "output_text"}:
                text = block.get("text")
                if isinstance(text, str):
                    text_length += len(text)
                    text_block_count += 1
        text_length += max(0, text_block_count - 1)
        if text_length > _MAX_DISPATCH_COMMAND_TEXT_LENGTH:
            # Long inputs stay unknown to avoid scanning their text on the server loop.
            entry.text_neutralized = None
        else:
            entry.text_neutralized = not (
                _attachment_count(entry.content) == 0
                and _is_command_entry(entry, claude_commands=True)
            )


def resolve_notice_token(
    conversation_id: str, token: str, *, hold: bool = False
) -> DrainedInput | None:
    """Drain the unheld input whose echo token is *token*, whatever text its echo carries.

    :param hold: Keep it in place, marked held, for :func:`release` or :func:`restore`.
    :returns: The drained input, or ``None`` when no unheld live input has the token.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id, {})
        for pending_id, entry in _active_entries(entries, now):
            if entry.notice_token != token or entry.held:
                continue
            if hold:
                entry.held = True
            else:
                entries.pop(pending_id)
                if not entries:
                    _forget_queue_locked(conversation_id)
            return _drained_input(entry)
        return None


def delivery_attributes_for(
    conversation_id: str, pending_id: str, *, with_submit_context: bool = False
) -> dict[str, object]:
    """Read one pending input's diagnostics without draining or changing its TTL."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        snapshot = copy.copy(entry) if entry is not None else None
    if snapshot is None:
        return {}
    attrs = delivery_attributes(snapshot)
    return {**attrs, **submit_context_attributes(snapshot)} if with_submit_context else attrs


def mark_delivery_stage(
    conversation_id: str,
    pending_id: str,
    stage: Literal["forward_requested", "forward_accepted"],
) -> None:
    """Remember the latest server-observed stage while an input is still pending."""
    if stage not in {"forward_requested", "forward_accepted"}:
        log_input_event(
            logging.getLogger(__name__),
            "native_input_invalid_delivery_stage",
            session_id=conversation_id,
            attributes={"pending_id": pending_id},
        )
        return
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None and entry.last_delivery_stage in {
            "server_queued",
            "forward_requested",
            "forward_accepted",
        }:
            entry.last_delivery_stage = stage


def mark_lifecycle(
    conversation_id: str,
    stable_id: str | None = None,
    *,
    pending_id: str | None = None,
    delivery_attempt_id: str | None = None,
    stage: NativeInputDeliveryStage,
    cause_class: NativeInputCauseClass | None = None,
    reason_code: str | None = None,
    native_turn_id: str | None = None,
    lifecycle_response_id: str | None = None,
) -> str | None:
    """Attach one identity-linked runner lifecycle edge to a queued input."""
    if stage not in _DELIVERY_STAGES:
        return None
    if cause_class is not None and cause_class not in _CAUSE_CLASSES:
        cause_class = None
    if reason_code is not None and not _DISPOSITION_CODE_RE.fullmatch(reason_code):
        reason_code = None
    if native_turn_id is not None and not _DISPOSITION_ID_RE.fullmatch(native_turn_id):
        native_turn_id = None
    if lifecycle_response_id is not None and not _DISPOSITION_ID_RE.fullmatch(
        lifecycle_response_id
    ):
        lifecycle_response_id = None
    with _lock:
        entry = _identified_entry_locked(
            conversation_id, stable_id, pending_id, delivery_attempt_id
        )
        if entry is None:
            return None
        entry.last_delivery_stage = stage
        if _shell_command_text(entry.content) and stage in {
            "native_turn_failed",
            "native_turn_cancelled",
            "native_turn_incomplete",
            "rejected_before_handoff",
        }:
            entry.retired = True
        if cause_class is not None:
            entry.cause_class = cause_class
        if reason_code is not None:
            entry.reason_code = reason_code
        if native_turn_id is not None:
            entry.native_turn_id = native_turn_id
        if lifecycle_response_id is not None:
            entry.lifecycle_response_id = lifecycle_response_id
        return entry.pending_id


def mark_delivery_held(
    conversation_id: str,
    stable_id: str | None = None,
    *,
    pending_id: str | None = None,
    delivery_attempt_id: str | None = None,
) -> str | None:
    """Renew a queued input's lease while its runner holds it before handing it to the agent."""
    with _lock:
        entry = _identified_entry_locked(
            conversation_id, stable_id, pending_id, delivery_attempt_id
        )
        if entry is None:
            return None
        entry.created_at = entry.delivery_held_at = _now()
        return entry.pending_id


def renew_queued(conversation_id: str) -> None:
    """Renew every live queued input's lease while its session's running turn heartbeats.

    Metadata only: expired entries are skipped here and left to the existing eviction paths.
    """
    with _lock:
        now = _now()
        for _pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now):
            if not entry.interrupted:
                entry.created_at = now


def seconds_since_delivery_held(conversation_id: str, pending_id: str) -> float | None:
    """How long ago the runner last reported holding this input, or ``None`` if it never did."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        held_at = entry.delivery_held_at if entry is not None else None
    return None if held_at is None else _now() - held_at


def seconds_since_receipt_renewed(conversation_id: str, pending_id: str) -> float | None:
    """Age of the latest queue lease renewal or explicit runner hold."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is None:
            return None
        renewed_at = entry.created_at
        if entry.delivery_held_at is not None:
            renewed_at = max(renewed_at, entry.delivery_held_at)
    return _now() - renewed_at


def _identified_entry_locked(
    conversation_id: str,
    stable_id: str | None,
    pending_id: str | None,
    delivery_attempt_id: str | None,
) -> _Entry | None:
    """Find the queued input an identity-linked runner event names. Caller holds :data:`_lock`."""
    identity = {
        key: value
        for key, value in {
            "input_stable_id": stable_id,
            "pending_id": pending_id,
            "delivery_attempt_id": delivery_attempt_id,
        }.items()
        if value is not None
    }
    if input_attributes(identity) != identity:
        return None
    if stable_id is None and (pending_id is None or delivery_attempt_id is None):
        return None
    _evict_stale_locked(conversation_id, _now())
    for entry in _pending.get(conversation_id, {}).values():
        if stable_id is not None and entry.stable_id != stable_id:
            continue
        if pending_id is not None and entry.pending_id != pending_id:
            continue
        if delivery_attempt_id is not None and entry.delivery_attempt_id != delivery_attempt_id:
            continue
        return entry
    return None


def classify_missing_native_record(entry: DrainedInput) -> DrainedInput:
    """Classify a skipped input from its strongest identity-linked evidence."""
    if entry.cause_class is not None:
        return entry
    if entry.interrupted or entry.last_delivery_stage in {
        "native_turn_cancelled",
        "native_turn_incomplete",
    }:
        return replace(
            entry,
            cause_class="interrupted_or_lifecycle",
            reason_code=entry.reason_code or "turn_interrupted",
        )
    if entry.last_delivery_stage in {"native_turn_accepted", "native_turn_completed"}:
        return replace(
            entry,
            cause_class="accepted_missing_native_record",
            reason_code="completed_without_native_record",
        )
    if entry.reason_code is not None:
        reason_code = entry.reason_code
    elif entry.last_delivery_stage == "native_turn_started":
        reason_code = "native_turn_started_without_outcome"
    elif entry.last_delivery_stage == "native_turn_failed":
        reason_code = "native_turn_failed_without_record"
    elif entry.last_delivery_stage in {"forward_requested", "forward_accepted"}:
        reason_code = "no_identity_linked_lifecycle"
    else:
        reason_code = "missing_delivery_evidence"
    return replace(entry, cause_class="unknown", reason_code=reason_code)


def resolve(
    conversation_id: str, pending_id: str, *, delivery_attempt_id: str | None = None
) -> DrainedInput | None:
    """
    Drop a pending entry by id and return it.

    Called to roll back a :func:`record` whose runner forward failed (so a
    never-delivered message doesn't replay as a ghost bubble), and to settle
    the exact entry a failed native turn named. Idempotent: dropping an
    unknown id is a no-op.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param pending_id: The id returned by :func:`record`, e.g.
        ``"pending_a1b2c3"``.
    :param delivery_attempt_id: When supplied, remove only this delivery attempt.
    :returns: The dropped entry, or ``None`` when no entry had that id.
    """
    with _lock:
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        entry = entries.get(pending_id)
        if delivery_attempt_id is not None and (
            entry is None or entry.delivery_attempt_id != delivery_attempt_id
        ):
            return None
        entries.pop(pending_id, None)
        if not entries:
            _forget_queue_locked(conversation_id)
        return _drained_input(entry) if entry is not None else None


def resolve_oldest(
    conversation_id: str, *, hold: bool = False, only: frozenset[str] | None = None
) -> DrainedInput | None:
    """
    Drain the oldest pending entry (FIFO) and return it.

    Called at the persist site when a native user message mirrored back
    from the transcript matches no entry by text (see
    :func:`resolve_matching_text`): the transcript can reformat text in
    ways the match does not normalize, and leaving such a message pending
    would double-render it alongside its stale entry. Draining here is by
    insertion order — the oldest entry is the best remaining guess.

    Returns the drained entry (id + content) so the caller can echo the
    id to clients AND merge its file blocks into the durable item — the
    transcript is text-only, so the image would otherwise vanish from
    history. Returns ``None`` when nothing is pending — e.g. a message
    typed directly in the TUI on a session with no queued web messages;
    the caller then renders it as a plain committed item.

    An entry the person cancelled by interrupting (see
    :func:`mark_interrupted`) is never the guess: it would hand its
    attachments and author to a later message, or take the place of the
    entry a ``/clear`` means to settle.

    :param conversation_id: Conversation/session id the message was
        persisted on, e.g. ``"conv_abc123"``.
    :param hold: Keep the entry in place, marked held, instead of removing it;
        the caller settles it with :func:`release` once the persist landed or
        :func:`restore` if it did not. Entries already held are skipped.
    :param only: Consider only these pending ids, e.g. an echo's
        :attr:`EchoForms.prepared`, so an input queued after the echo isn't taken.
    :returns: The drained :class:`DrainedInput`, or ``None`` when no
        entry was pending, or only held or interrupted ones remain.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        # Insertion order = FIFO; the first live, unheld key is the oldest entry.
        oldest_id = next(
            (
                pid
                for pid, entry in _active_entries(entries, now)
                if not entry.held and not entry.interrupted and (only is None or pid in only)
            ),
            None,
        )
        if oldest_id is None:
            return None
        entry = entries[oldest_id]
        if hold:
            entry.held = True
        else:
            entries.pop(oldest_id)
            if not entries:
                _forget_queue_locked(conversation_id)
        return _drained_input(entry)


def mark_uncertain(conversation_id: str) -> None:
    """
    Flag every queued, unheld entry as possibly already mirrored.

    Called right after a mirror that matched no entry drained the oldest one
    by position. The mirror's true owner may be any entry still queued (its
    text was reformatted beyond what matching normalizes), so those entries
    can no longer be declared undelivered with confidence: a later match that
    jumps over them drains them as ``uncertain`` instead of ``skipped``.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    """
    with _lock:
        for entry in _pending.get(conversation_id, {}).values():
            if not entry.held:
                entry.uncertain = True


def pending_ids(conversation_id: str) -> list[str]:
    """
    Return the ids of the session's queued, unheld entries, oldest first.

    Lets the interrupt route note which messages were queued at the moment of
    the Stop, before it forwards the interrupt (see :func:`mark_interrupted`).

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: Pending ids such as ``["pending_a1b2c3"]``; empty when nothing
        is queued.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return [
            pending_id
            for pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now)
            if not entry.held
        ]


def mark_interrupted(conversation_id: str, ids: Iterable[str]) -> None:
    """
    Flag entries the person cancelled by interrupting the session's turn.

    The agent may never record a message cancelled before it reached the
    transcript, so a later match that jumps over one drains it quietly instead
    of recording it as undelivered. Only entries still queued and unheld are
    flagged: one a mirror already took is settled, and one recorded after the
    ids were read (a message sent right after Stop) is not a cancelled one.
    Marking is per process, like the entries themselves.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param ids: Ids read with :func:`pending_ids` before the interrupt was
        forwarded, e.g. ``["pending_a1b2c3"]``.
    """
    with _lock:
        entries = _pending.get(conversation_id, {})
        for pending_id in ids:
            entry = entries.get(pending_id)
            if entry is not None and not entry.held:
                entry.interrupted = True


def mark_handed_off_interrupted(conversation_id: str) -> list[str]:
    """
    Flag queued entries the agent had taken when it reported its turn interrupted.

    An interrupt that does not come from the web Stop button (a declined
    approval, Esc in the terminal) still cancels the input the agent queued
    for that turn; Codex discards it. Entries not yet handed to the agent stay
    live, since they still reach a later turn.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: Ids of the entries flagged, oldest first, e.g. ``["pending_a1b2c3"]``.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        marked: list[str] = []
        for pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now):
            if not entry.held and entry.last_delivery_stage in _HANDED_OFF_STAGES:
                entry.interrupted = True
                marked.append(pending_id)
        return marked


def restore(conversation_id: str, drained: DrainedInput) -> None:
    """
    Put a drained entry back into the pending queue.

    Compensation for a drain whose persist did not land (a deduplicated
    retry, or an append that raised): the entry belongs to a LATER mirror.
    An entry drained with ``hold=True`` never left the queue, so it is
    simply unheld in place, keeping its slot and order. One that is gone
    (drained without ``hold``, or evicted by the TTL meanwhile) returns to
    the FRONT, since it was the oldest when drained. Compensation never
    evicts: a queue that refilled meanwhile may exceed the cap by the
    restored entries until the next :func:`record` trims unheld ones.
    A reconstructed entry keeps its uncertainty so a later mirror cannot
    declare a possibly recorded message undelivered.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param drained: The entry returned by :func:`resolve_oldest` or
        :func:`resolve_matching_text`.
    """
    entry = _Entry(
        pending_id=drained.pending_id,
        content=copy.deepcopy(drained.content),
        created_by=drained.created_by,
        origin=drained.origin,
        stable_id=drained.stable_id,
        background_titles_enabled=drained.background_titles_enabled,
        interrupted=drained.interrupted,
        uncertain=drained.uncertain,
        input_enqueued_at_ms=drained.input_enqueued_at_ms,
        delivery_attempt_id=drained.delivery_attempt_id,
        last_delivery_stage=drained.last_delivery_stage,
        cause_class=drained.cause_class,
        reason_code=drained.reason_code,
        native_turn_id=drained.native_turn_id,
        lifecycle_response_id=drained.lifecycle_response_id,
        notice_token=drained.notice_token,
        text_neutralized=drained.text_neutralized,
        created_at=(
            drained.created_at
            if _shell_command_text(drained.content) and drained.created_at is not None
            else _now()
        ),
        recorded_at=drained.recorded_at if drained.recorded_at is not None else _now(),
        delivery_held_at=drained.delivery_held_at,
        retired=drained.retired,
        predecessor_gap_ms=drained.predecessor_gap_ms,
        queued_behind=drained.queued_behind,
        state_at_submit=drained.state_at_submit,
    )
    with _lock:
        entries = _pending.get(conversation_id, {})
        current = entries.get(drained.pending_id)
        if current is not None:
            current.held = False
            return
        _pending[conversation_id] = {drained.pending_id: entry, **entries}


def release(conversation_id: str, drained: DrainedInput) -> None:
    """
    Drop a held entry whose persist landed.

    Idempotent: an entry already gone (evicted by the TTL, or drained without
    ``hold``) is a no-op.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param drained: The entry returned by :func:`resolve_oldest` or
        :func:`resolve_matching_text` with ``hold=True``.
    """
    with _lock:
        entries = _pending.get(conversation_id)
        if entries is None:
            return
        entries.pop(drained.pending_id, None)
        if not entries:
            _forget_queue_locked(conversation_id)


@dataclass(frozen=True)
class EchoSnapshot:
    """A conversation's queued inputs and their cached forms, listed on the loop."""

    text_normalizer: Callable[[str], str]
    # (pending id, content, cached normalized form, cached raw form) per queued input.
    entries: tuple[tuple[str, list[dict[str, Any]], str | None, str | None], ...]


@dataclass(frozen=True)
class EchoForms:
    """An echo's comparable text, and per attachment count its marker-stripped form."""

    needle: str
    marker_needles: dict[int, str]
    prepared: frozenset[str]
    text_normalizer: Callable[[str], str]
    # Forms computed for snapshot entries that had none; stored by resolve_matching_text.
    entry_forms: dict[str, str]
    # Raw forms distinguish inputs dispatched without neutralization.
    raw_needle: str
    raw_entry_forms: dict[str, str]
    raw_marker_needles: dict[int, str]


def echo_snapshot(conversation_id: str, text_normalizer: Callable[[str], str]) -> EchoSnapshot:
    """List the queued inputs :func:`prepare_echo` needs; call on the loop."""
    with _lock:
        entries = _pending.get(conversation_id) or {}
        return EchoSnapshot(
            text_normalizer,
            tuple(
                (
                    pid,
                    entry.content,
                    entry.comparable_texts.get(text_normalizer),
                    entry.comparable_texts.get(None),
                )
                for pid, entry in entries.items()
            ),
        )


def prepare_echo(snapshot: EchoSnapshot, text: str) -> EchoForms:
    """Normalize *text* and the snapshot's uncached entries, in a worker thread.

    Never takes the queue lock: a queued entry's content never changes after it is queued.
    """

    def comparable(value: str) -> str:
        return _collapse_whitespace(snapshot.text_normalizer(value))

    counts = {_attachment_count(content) for _pid, content, _form, _raw in snapshot.entries} - {0}
    entry_forms = {
        pid: comparable(_content_text(content))
        for pid, content, form, _raw in snapshot.entries
        if form is None
    }
    raw_entry_forms = {
        pid: _collapse_whitespace(_content_text(content))
        for pid, content, _form, raw in snapshot.entries
        if raw is None
    }
    stripped_markers = {count: _strip_generated_markers(text, count) for count in counts}
    return EchoForms(
        needle=comparable(text),
        marker_needles={count: comparable(value) for count, value in stripped_markers.items()},
        prepared=frozenset(pid for pid, _content, _form, _raw in snapshot.entries),
        text_normalizer=snapshot.text_normalizer,
        entry_forms=entry_forms,
        raw_needle=_collapse_whitespace(text),
        raw_entry_forms=raw_entry_forms,
        raw_marker_needles={
            count: _collapse_whitespace(value) for count, value in stripped_markers.items()
        },
    )


def resolve_matching_text(
    conversation_id: str,
    text: str,
    *,
    hold: bool = False,
    shell_command: bool = False,
    claude_commands: bool = False,
    report_ambiguity: bool = False,
    text_normalizer: Callable[[str], str] | None = None,
    notice_token: str | None = None,
    echo_forms: EchoForms | None = None,
) -> MatchedDrain:
    """
    Drain through the first pending entry whose text matches ``text``.

    If an earlier web message was injected but the TUI never recorded it (it
    errored, the host died mid-paste, a hook failed closed), FIFO draining
    would consume that lost entry when the next recorded message is mirrored
    and name it in ``session.input.consumed`` — every client would settle the
    wrong bubble. Matching the mirrored text selects the right entry and
    returns the older skipped entries so the caller can surface them as
    undelivered web messages.

    Identical texts match in queue order, except that an entry the person
    cancelled by interrupting yields to a later live one with the same text
    when no other live input intervenes. Otherwise, a delayed pre-Stop echo
    could incorrectly declare the intervening message lost.
    Shells prefer non-retired matches, including ones held for persistence;
    retired correlation is a fallback only when no such match exists.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param text: User-message text mirrored from the native transcript.
    :param shell_command: Match a command without its ``!`` prefix and leave
        all older inputs queued; shell mirrors cannot establish prompt loss.
    :param claude_commands: The session runs Claude Code, so its own commands
        (``!`` shell commands and bare exit words) are not known lost either
        when a later match jumps over them; see :func:`_is_command_entry`.
    :param report_ambiguity: Mark duplicate normalized matches in ``match_method``
        without changing normal queue consumption. This is checked under the queue lock.
    :param text_normalizer: A transport's text transformation, applied to both the
        mirror and each entry before the whitespace and attachment-marker comparisons.
    :param notice_token: Consider only the input whose echo token this is.
    :param echo_forms: ``text``'s forms from :func:`prepare_echo`, so it isn't renormalized
        here; it must come from the same ``text_normalizer``.
    :param hold: Keep the matched and skipped entries in place, marked held,
        instead of removing them; the caller settles each with
        :func:`release` or :func:`restore`. Entries already held are skipped.
    :returns: Matched entry plus the older entries it jumped over — at most
        :data:`_MAX_ENTRIES_PER_CONVERSATION` of them, oldest first, split
        into ``skipped`` (known lost) and ``uncertain`` (queued when a
        positional drain happened, see :func:`mark_uncertain`, or cancelled
        by an interrupt, see :func:`mark_interrupted`); any beyond the cap
        stay queued for a later drain — or no match with empty lists when
        nothing carries this text (e.g. it was typed directly in the TUI).
        The matched entry is reported as such even when it was interrupted.
    """

    def comparable_text(value: str) -> str:
        return _collapse_whitespace(text_normalizer(value) if text_normalizer else value)

    def entry_text(entry: _Entry, normalizer: Callable[[str], str] | None) -> str:
        # With echo_forms, every candidate's form was computed off the loop by prepare_echo.
        if (cached := entry.comparable_texts.get(normalizer)) is None:
            value = _content_text(entry.content)
            cached = _collapse_whitespace(normalizer(value) if normalizer else value)
            entry.comparable_texts[normalizer] = cached
        return cached

    marker_needles: dict[int, str] = dict(echo_forms.marker_needles) if echo_forms else {}
    raw_marker_needles: dict[int, str] = dict(echo_forms.raw_marker_needles) if echo_forms else {}

    def marker_needle(attachments: int, *, raw: bool = False) -> str:
        needles = raw_marker_needles if raw else marker_needles
        if (needle := needles.get(attachments)) is None:
            stripped = _strip_generated_markers(text, attachments)
            needle = _collapse_whitespace(stripped) if raw else comparable_text(stripped)
            needles[attachments] = needle
        return needle

    exact_needle = echo_forms.needle if echo_forms else comparable_text(text)
    if text_normalizer is None:
        raw_needle = exact_needle
    else:
        raw_needle = echo_forms.raw_needle if echo_forms else _collapse_whitespace(text)

    def matches_dispatch_text(entry: _Entry, attachments: int = 0) -> bool:
        if entry.text_neutralized is False:
            needle = marker_needle(attachments, raw=True) if attachments else raw_needle
            return entry_text(entry, None) == needle
        # Unknown dispatches use normalized text so look-alike twins keep queue order.
        needle = marker_needle(attachments) if attachments else exact_needle
        return entry_text(entry, text_normalizer) == needle

    def matches_attachment(entry: _Entry, *, dispatch_form: bool = False) -> bool:
        attachments = 0 if shell_command else _attachment_count(entry.content)
        if not attachments:
            return False
        plain = entry_text(entry, text_normalizer)
        return bool(plain) and (
            matches_dispatch_text(entry, attachments)
            if dispatch_form
            else marker_needle(attachments) == plain
        )

    if not exact_needle:
        return MatchedDrain(matched=None, skipped=[])
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            return MatchedDrain(matched=None, skipped=[])
        if echo_forms is not None:
            for pid, form in echo_forms.entry_forms.items():
                if (entry := entries.get(pid)) is not None:
                    entry.comparable_texts.setdefault(echo_forms.text_normalizer, form)
            for pid, form in echo_forms.raw_entry_forms.items():
                if (entry := entries.get(pid)) is not None:
                    entry.comparable_texts.setdefault(None, form)
        candidates = list(entries.items() if shell_command else _active_entries(entries, now))
        if echo_forms is not None:
            # An input is queued before its dispatch, so one queued after its echo arrived
            # can't be its source; skipping it keeps its normalization off the loop.
            candidates = [(pid, entry) for pid, entry in candidates if pid in echo_forms.prepared]
        if notice_token is not None:
            candidates = [
                (pid, entry) for pid, entry in candidates if entry.notice_token == notice_token
            ]
        if shell_command and any(
            not entry.retired and _shell_command_text(entry.content) == exact_needle
            for _pid, entry in candidates
        ):
            # Held matches still own their mirrors while persistence is in progress.
            candidates = [(pid, entry) for pid, entry in candidates if not entry.retired]
        ordered = [(pid, entry) for pid, entry in candidates if not entry.held]
        texts = [
            _shell_command_text(entry.content)
            if shell_command
            else entry_text(entry, text_normalizer)
            for _pid, entry in ordered
        ]
        # Two passes. An exact (whitespace-collapsed) match first, so two
        # messages that differ only in a marker-like phrase the person typed
        # at the front stay distinct. Then, for entries carrying attachments:
        # the executor pastes one generated marker line per file block ahead
        # of the text, so drop exactly that many from the mirror and compare
        # with the entry's own text — typed marker-like text still counts.
        interrupted = [entry.interrupted for _pid, entry in ordered]
        match_index = None
        # Compare each input in its dispatch form before the normalized fallback.
        if text_normalizer is not None and not shell_command:
            dispatch_matches = [
                index
                for index, (_pid, entry) in enumerate(ordered)
                if matches_dispatch_text(entry)
            ]
            match_index = _prefer_live(dispatch_matches, interrupted)
        matched_dispatch_form = match_index is not None
        if match_index is None:
            match_index = _first_match(texts, exact_needle, interrupted)
        match_method = "normalized_text"
        if match_index is None:
            match_method = "attachment_normalized_text"
            if text_normalizer is not None and not shell_command:
                dispatch_matches = [
                    index
                    for index, (_pid, entry) in enumerate(ordered)
                    if matches_attachment(entry, dispatch_form=True)
                ]
                match_index = _prefer_live(dispatch_matches, interrupted)
                matched_dispatch_form = match_index is not None
            if match_index is None:
                marker_matches = [
                    index
                    for index, (_pid, entry) in enumerate(ordered)
                    if matches_attachment(entry)
                ]
                match_index = _prefer_live(marker_matches, interrupted)
        if match_index is None:
            return MatchedDrain(matched=None, skipped=[])
        if report_ambiguity:
            matches = 0
            for _pid, entry in candidates:
                if matched_dispatch_form:
                    matches += (
                        matches_attachment(entry, dispatch_form=True)
                        if match_method == "attachment_normalized_text"
                        else matches_dispatch_text(entry)
                    )
                    continue
                plain = entry_text(entry, text_normalizer)
                if plain == exact_needle or matches_attachment(entry):
                    matches += 1
            if matches > 1:
                match_method = f"ambiguous_{match_method}"
        # Bound one drain's work: report at most a cap's worth of skipped
        # entries (oldest first) and leave the rest queued for later drains, so
        # a queue that overflowed after a rolled-back append never yields an
        # unbounded append downstream. The matched entry itself always drains.
        skipped_entries = (
            [] if shell_command else ordered[:match_index][:_MAX_ENTRIES_PER_CONVERSATION]
        )
        matched_id, matched_entry = ordered[match_index]
        for pending_id, entry in [*skipped_entries, (matched_id, matched_entry)]:
            if hold:
                entry.held = True
            else:
                entries.pop(pending_id, None)
        if not entries:
            _forget_queue_locked(conversation_id)
        # An entry a positional drain may have settled, or that the person
        # cancelled with Stop, is drained without an undelivered record.
        lost: list[DrainedInput] = []
        uncertain: list[DrainedInput] = []
        for _pending_id, entry in skipped_entries:
            if (
                entry.uncertain
                or entry.interrupted
                or _is_command_entry(entry, claude_commands=claude_commands)
            ):
                uncertain.append(_drained_input(entry))
            else:
                lost.append(_drained_input(entry))
        return MatchedDrain(
            matched=_drained_input(matched_entry),
            match_method=match_method,
            skipped=lost,
            uncertain=uncertain,
        )


def has_pending(conversation_id: str) -> bool:
    """
    Report whether a session still holds an un-consumed message.

    Cheap check for the session list: while a message waits for its runner
    to boot, the session is working even though no turn has started yet.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: ``True`` iff at least one non-stale pending entry exists that the
        person has not cancelled by interrupting (see :func:`mark_interrupted`).
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return any(
            not entry.interrupted
            for _pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now)
        )


def has_recent_web_input(conversation_id: str) -> bool:
    """
    Report whether a web prompt recorded within the TTL is still awaiting its mirror.

    The request-phase policy hook reads this to skip re-gating a prompt the web
    composer already gated. It counts from the record time, or from the latest
    runner hold report if later, so a runner still holding the input keeps it
    exempt. Heartbeat renewal does not move this clock.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: ``True`` iff an entry whose record or hold time is within
        :data:`_TTL_S` is live and not cancelled by interrupting (see
        :func:`mark_interrupted`).
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return any(
            not entry.interrupted and now - _policy_clock(entry) <= _TTL_S
            for _pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now)
        )


def _policy_clock(entry: _Entry) -> float:
    """Latest of the record time and the runner's most recent hold report."""
    if entry.delivery_held_at is None:
        return entry.recorded_at
    return max(entry.recorded_at, entry.delivery_held_at)


def snapshot_for(conversation_id: str) -> list[dict[str, Any]]:
    """
    Return un-consumed messages for one session, for snapshot replay.

    Read by ``GET /v1/sessions/{id}`` so a client that (re)connects
    after posting a native web message (or after navigating away and
    back) re-hydrates the optimistic bubble. The live SSE stream has no
    replay buffer, so without this the bubble would show nothing until
    the transcript round-trip persists the message.

    Returns deep copies of the stored content so a caller mutating the
    replayed entry cannot poison the index. Entries the person cancelled by
    interrupting (see :func:`mark_interrupted`) are left out, so a reload does
    not redraw a bubble the web client already cleared. The request-phase policy
    dedup reads :func:`has_recent_web_input` instead, not this snapshot.

    :param conversation_id: Conversation/session id to query, e.g.
        ``"conv_abc123"``.
    :returns: Insertion-ordered list of dicts, each with ``"pending_id"``
        and ``"content"`` keys, plus an optional ``"created_by"`` key
        when the sender identity was recorded at
        :func:`record` time, e.g. ``[{"pending_id": "pending_a1b2c3",
        "content": [{"type": "input_text", "text": "hi"}],
        "created_by": "alice@example.com"}]``.  ``"created_by"`` is
        omitted (not ``null``) when unknown, keeping the wire shape
        backward-compatible with older clients.  Empty list when the
        session has no un-consumed messages.
    """
    return snapshot_and_dropped(conversation_id)[0]


def snapshot_and_dropped(conversation_id: str) -> tuple[list[dict[str, Any]], int]:
    """
    Return :func:`snapshot_for` and :func:`dropped_count` from one lock and expiry pass.

    The session read uses this so the waiting list and the drop count describe
    the same instant.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: ``(snapshot, dropped)``.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id) or {}
        snapshot = [
            {
                "pending_id": entry.pending_id,
                "content": copy.deepcopy(entry.content),
                **({"created_by": entry.created_by} if entry.created_by is not None else {}),
                **({"origin": entry.origin} if entry.origin is not None else {}),
            }
            for _pending_id, entry in _active_entries(entries, now)
            if not entry.interrupted
        ]
        return snapshot, _cap_drops.get(conversation_id, 0)


def _drained_input(entry: _Entry) -> DrainedInput:
    """Copy a pending entry into the public drained shape."""
    return DrainedInput(
        pending_id=entry.pending_id,
        content=copy.deepcopy(entry.content),
        created_by=entry.created_by,
        origin=entry.origin,
        stable_id=entry.stable_id,
        background_titles_enabled=entry.background_titles_enabled,
        interrupted=entry.interrupted,
        uncertain=entry.uncertain,
        input_enqueued_at_ms=entry.input_enqueued_at_ms,
        delivery_attempt_id=entry.delivery_attempt_id,
        last_delivery_stage=entry.last_delivery_stage,
        cause_class=entry.cause_class,
        reason_code=entry.reason_code,
        native_turn_id=entry.native_turn_id,
        lifecycle_response_id=entry.lifecycle_response_id,
        notice_token=entry.notice_token,
        text_neutralized=entry.text_neutralized,
        created_at=entry.created_at,
        recorded_at=entry.recorded_at,
        delivery_held_at=entry.delivery_held_at,
        retired=entry.retired,
        predecessor_gap_ms=entry.predecessor_gap_ms,
        queued_behind=entry.queued_behind,
        state_at_submit=entry.state_at_submit,
    )


def _content_text(content: list[dict[str, Any]]) -> str:
    """Extract text blocks from a pending-input content list."""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in {"input_text", "text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _first_match(texts: list[str], needle: str, interrupted: list[bool]) -> int | None:
    """
    Index of the first non-empty text equal to ``needle``, preferring a live one.

    Equality only: an unanchored suffix check (``"noyes".endswith("yes")``)
    can pick an unrelated queued entry whenever its text happens to trail a
    different accepted prompt, handing that entry's file attachments to the
    wrong persisted message.

    :param texts: Whitespace-collapsed queued entry texts in queue order.
    :param needle: The whitespace-collapsed mirrored text.
    :param interrupted: Per entry, whether the person cancelled it by interrupting.
    :returns: The matching index (see :func:`_prefer_live`), or ``None``.
    """
    if not needle:
        return None
    return _prefer_live(
        [index for index, text in enumerate(texts) if text and text == needle], interrupted
    )


def _prefer_live(candidates: list[int], interrupted: list[bool]) -> int | None:
    """
    Prefer a live resend only when it cannot skip another live input.

    A resend of the same text after Stop leaves a cancelled entry and a live
    one that match the same mirror. Prefer the resend unless another live
    input intervenes: text alone cannot rule out a delayed original echo,
    and choosing the resend would incorrectly mark that intervening input lost.

    :param candidates: Queue indices of the entries that match, oldest first.
    :param interrupted: Per entry, whether the person cancelled it by interrupting.
    :returns: The chosen index, or ``None`` when there are no candidates.
    """
    if not candidates:
        return None
    first = candidates[0]
    for index in candidates:
        if not interrupted[index]:
            return first if any(not flag for flag in interrupted[first:index]) else index
    return first


def _collapse_whitespace(text: str) -> str:
    """Collapse whitespace runs so paste and mirror spacing differences cancel out."""
    return " ".join(text.split())


def _is_command_entry(entry: _Entry, *, claude_commands: bool) -> bool:
    """
    Whether a queued entry is a command the agent runs itself, not a prompt.

    Claude folds a plain prompt queued behind a turn in at the next tool call,
    but holds a ``/`` command or a ``!`` shell command until the turn ends, so
    the older command is recorded after the later prompt. A bare exit word
    quits Claude without recording a prompt at all. Either way, a later match
    jumping over the entry does not show it was lost.

    :param entry: Queued web entry, e.g. one holding ``"!git status"``.
    :param claude_commands: Also count Claude Code's ``!`` shell commands and
        exit words; ``/``-led text counts for every harness.
    :returns: Whether the entry is such a command.
    """
    return is_command_text(_content_text(entry.content), claude_commands=claude_commands)


def _attachment_count(content: list[dict[str, Any]]) -> int:
    """Number of file blocks in queued content — one generated marker line each."""
    return sum(
        1
        for block in content
        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_BLOCK_TYPES
    )


def _strip_generated_markers(text: str, count: int) -> str:
    """
    Drop up to ``count`` generated attachment marker lines from the front of a mirror.

    Stops early when the text has fewer leading marker lines, so nothing but
    the executor's own prefix is ever removed.

    :param text: Mirrored transcript text, e.g.
        ``"[Attached: /tmp/x.png]\\n\\nlook at this"``.
    :param count: File blocks on the queued message the mirror is compared to.
    :returns: The text behind the generated markers, e.g. ``"look at this"``.
    """
    for _ in range(count):
        stripped, removed = _ONE_LEADING_ATTACHMENT_MARKER_RE.subn("", text, count=1)
        if not removed:
            break
        text = stripped
    return text


def _shell_command_text(content: list[dict[str, Any]]) -> str:
    """Normalize a web shell input by removing one shell-mode prefix."""
    text = _collapse_whitespace(_content_text(content))
    return text[1:].lstrip() if text.startswith("!") else ""


def resolve_shell_command(
    conversation_id: str, command: str, *, hold: bool = False
) -> DrainedInput | None:
    """Settle a web ``!command`` matching a shell input mirror.

    Shell inputs can overtake queued prompts, so they provide no evidence that
    older entries were lost. Output halves and unmatched terminal input must
    not consume a pending prompt.

    :param conversation_id: Session whose pending inputs are searched.
    :param command: Mirrored command without the shell-mode ``!`` prefix.
    :param hold: Keep the entry for rollback until persistence succeeds.
    :returns: The matching entry, or ``None`` without changing the queue.
    """
    return resolve_matching_text(conversation_id, command, hold=hold, shell_command=True).matched


def reset_for_tests() -> None:
    """
    Clear the entire index. For test isolation only.

    The index is process-global; a leaked entry would change the replay
    behavior of a later test. Not for production callers — there is no
    legitimate runtime use case for wiping it.
    """
    with _lock:
        _pending.clear()
        _cap_drops.clear()
        _last_recorded_ms.clear()
