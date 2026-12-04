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
"""

from __future__ import annotations

import copy
import functools
import logging
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Concatenate, Literal, ParamSpec, TypeVar

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN
from omnigent.native.input_diagnostics import input_attributes, log_input_event

# A pending entry is evicted this many seconds after it was recorded
# if it was never drained by a matching persisted message. Covers the
# vendor-TUI-never-accepted-the-message ghost; long enough that a slow
# transcript round-trip on a busy session still drains normally.
_TTL_S: float = 600.0

# Hard cap on unheld queued entries per conversation, enforced by
# :func:`record`: the oldest unheld entries are evicted when a new one would
# exceed it (never the new one itself). Bounds the snapshot replay and the
# persist site's append (each skipped entry becomes two rows). Far above any
# real queue: nobody sends this many messages within the TTL with none echoed
# back.
_MAX_ENTRIES_PER_CONVERSATION = 64

# One attachment reference line a native executor prepends to a pasted message
# ("[Attached: /tmp/x.png]", "[Attached file: …]", "[Attachment x could not be
# loaded]"), anchored to the start of the text. The matcher removes exactly as
# many of these as the queued message has file blocks, so a marker-like phrase
# the person typed is never mistaken for a generated one.
_ONE_LEADING_ATTACHMENT_MARKER_RE = re.compile(rf"^\s*(?:{ATTACHMENT_MARKER_STRIP_PATTERN})\s*")
_ATTACHMENT_BLOCK_TYPES = frozenset({"input_image", "input_file"})

# Words Claude Code's composer treats as /exit when sent on their own.
_CLAUDE_EXIT_WORDS = frozenset({"exit", "quit", ":q", ":q!", ":wq", ":wq!"})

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
    :param interrupted: Whether the person interrupted the turn while this
        entry was queued. Preserved when the entry is restored so it remains
        hidden and settles quietly as an uncertain entry.
    :param uncertain: Whether a positional drain may already have mirrored
        this entry. Restore must preserve that evidence even after eviction.
    """

    pending_id: str
    content: list[dict[str, Any]]
    created_by: str | None = None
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
    uncertain: bool = False
    # Hidden context sent with the message, as each harness may append it to the echo.
    framework_notes: tuple[str, ...] = ()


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
    :param created_at: ``time.monotonic()`` timestamp at record time,
        used only for TTL eviction.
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
    stable_id: str | None = None
    background_titles_enabled: bool = True
    # Lambda (not ``_now`` directly) so a monkeypatched ``_now`` is
    # resolved at construction time rather than bound at class def.
    created_at: float = field(default_factory=lambda: _now())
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
    framework_notes: tuple[str, ...] = ()


# Per-conversation mapping conversation_id → {pending_id: entry}. The
# inner dict is insertion-ordered (FIFO), which :func:`resolve_oldest`
# relies on to drain the oldest matching message first. Empty inner
# dicts are popped eagerly so the index doesn't accrete stale keys.
_pending: WorkspaceScopedCache[str, dict[str, _Entry]] = WorkspaceScopedCache()
_lock = threading.Lock()


def _evict_stale_locked(conversation_id: str, now: float) -> None:
    """
    Drop entries older than :data:`_TTL_S` for one conversation.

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
    stale = [pid for pid, entry in entries.items() if now - entry.created_at > _TTL_S]
    if stale:
        logging.getLogger(__name__).warning(
            "Stopped tracking %d waiting message(s) for session %s after %.0f s",
            len(stale),
            conversation_id,
            _TTL_S,
        )
    for pid in stale:
        entries.pop(pid, None)
        _note_drop_locked(conversation_id, pid, "expired")
    if not entries:
        _pending.pop(conversation_id, None)


def make_pending_id(conversation_id: str, stable_id: str | None = None) -> str:
    """Give durable and transient copies of one input the same session-scoped id."""
    identifier = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:pending-input:{conversation_id}:{stable_id}")
        if stable_id is not None
        else uuid.uuid4()
    )
    return f"pending_{identifier.hex}"


# Per conversation, how many entries expiry or the cap dropped since they were last
# reported, by (from a peer, why); reported outside the lock.
_dropped: WorkspaceScopedCache[str, Counter[tuple[bool, str]]] = WorkspaceScopedCache()
DropListener = Callable[[str, bool, str], None]
_drop_listener: DropListener | None = None


def set_drop_listener(listener: DropListener | None) -> None:
    """Install (or clear) the callback told of each dropped entry: (session, from peer, why)."""
    global _drop_listener
    _drop_listener = listener


_Params = ParamSpec("_Params")
_Result = TypeVar("_Result")
DepthListener = Callable[[str, int], None]
_depth_listener: DepthListener | None = None


def set_depth_listener(listener: DepthListener | None) -> None:
    """Install (or clear) the callback told how many messages wait after each change."""
    global _depth_listener
    _depth_listener = listener


def _note_drop_locked(conversation_id: str, pending_id: str, reason: str) -> None:
    """Count one dropped entry for its conversation. Caller must hold :data:`_lock`."""
    from_peer = _senders.get((conversation_id, pending_id)) is not None
    _dropped.setdefault(conversation_id, Counter())[(from_peer, reason)] += 1


def _report_drops(conversation_id: str) -> None:
    """Tell the drop listener about this conversation's entries dropped since last time.

    A drop also changes how many wait, so the depth listener hears the new count too:
    an expiry swept by a plain read would otherwise leave the old depth standing.
    """
    with _lock:
        counts = _dropped.pop(conversation_id, None)
    if counts and _depth_listener is not None:
        # The read below finds nothing new to drop, so it doesn't come back here.
        depth = len(outstanding(conversation_id))
        try:
            _depth_listener(conversation_id, depth)
        except Exception:
            logging.getLogger(__name__).debug("Depth listener failed", exc_info=True)
    listener = _drop_listener
    if not counts or listener is None:
        return
    for (from_peer, reason), count in counts.items():
        for _ in range(count):
            try:
                listener(conversation_id, from_peer, reason)
            except Exception:
                logging.getLogger(__name__).debug("Drop listener failed", exc_info=True)


def _reports_drops(
    function: Callable[Concatenate[str, _Params], _Result],
) -> Callable[Concatenate[str, _Params], _Result]:
    """Report the entries a reading function's expiry sweep dropped, after it returns."""

    @functools.wraps(function)
    def wrapper(conversation_id: str, *args: _Params.args, **kwargs: _Params.kwargs) -> _Result:
        try:
            return function(conversation_id, *args, **kwargs)
        finally:
            _report_drops(conversation_id)

    return wrapper


def _reports_depth(
    function: Callable[Concatenate[str, _Params], _Result],
) -> Callable[Concatenate[str, _Params], _Result]:
    """Tell the depth listener how many messages wait for the session after ``function``."""

    @functools.wraps(function)
    def wrapper(conversation_id: str, *args: _Params.args, **kwargs: _Params.kwargs) -> _Result:
        try:
            return function(conversation_id, *args, **kwargs)
        finally:
            _report_drops(conversation_id)
            listener = _depth_listener
            if listener is not None:
                try:
                    listener(conversation_id, len(outstanding(conversation_id)))
                except Exception:
                    logging.getLogger(__name__).debug("Depth listener failed", exc_info=True)

    return wrapper


@_reports_depth
def record(
    conversation_id: str,
    content: list[dict[str, Any]],
    created_by: str | None = None,
    stable_id: str | None = None,
    *,
    background_titles_enabled: bool = True,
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
        entry = _Entry(
            pending_id=pending_id,
            content=copy.deepcopy(content),
            created_by=created_by,
            stable_id=stable_id,
            background_titles_enabled=background_titles_enabled,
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
    persist's drain, so the queue never exceeds twice the cap.

    :param entries: One conversation's ``{pending_id: entry}`` map.
    :param conversation_id: Its conversation, for the log and the drop report.
    """
    unheld = [pid for pid, entry in entries.items() if not entry.held]
    excess = len(unheld) - _MAX_ENTRIES_PER_CONVERSATION
    if excess <= 0:
        return
    logging.getLogger(__name__).warning(
        "Dropped %d waiting message record(s) for session %s past the cap of %d",
        excess,
        conversation_id,
        _MAX_ENTRIES_PER_CONVERSATION,
    )
    for pending_id in unheld[:excess]:
        entries.pop(pending_id, None)
        _note_drop_locked(conversation_id, pending_id, "over_cap")


def pending_id_for_stable_id(conversation_id: str, stable_id: str) -> str | None:
    """
    Return the live pending id recorded for a web client's stable message id.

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


def delivery_attributes_for(conversation_id: str, pending_id: str) -> dict[str, object]:
    """Read one pending input's diagnostics without draining or changing its TTL."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        snapshot = copy.copy(entry) if entry is not None else None
    return delivery_attributes(snapshot) if snapshot is not None else {}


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
    identity = {
        key: value
        for key, value in {
            "input_stable_id": stable_id,
            "pending_id": pending_id,
            "delivery_attempt_id": delivery_attempt_id,
        }.items()
        if value is not None
    }
    if input_attributes(identity) != identity or stage not in _DELIVERY_STAGES:
        return None
    if stable_id is None and (pending_id is None or delivery_attempt_id is None):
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
        _evict_stale_locked(conversation_id, _now())
        for entry in _pending.get(conversation_id, {}).values():
            if stable_id is not None and entry.stable_id != stable_id:
                continue
            if pending_id is not None and entry.pending_id != pending_id:
                continue
            if (
                delivery_attempt_id is not None
                and entry.delivery_attempt_id != delivery_attempt_id
            ):
                continue
            entry.last_delivery_stage = stage
            if cause_class is not None:
                entry.cause_class = cause_class
            if reason_code is not None:
                entry.reason_code = reason_code
            if native_turn_id is not None:
                entry.native_turn_id = native_turn_id
            if lifecycle_response_id is not None:
                entry.lifecycle_response_id = lifecycle_response_id
            return entry.pending_id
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


@_reports_depth
def resolve(conversation_id: str, pending_id: str) -> DrainedInput | None:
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
    :returns: The dropped entry, or ``None`` when no entry had that id.
    """
    with _lock:
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        entry = entries.pop(pending_id, None)
        if not entries:
            _pending.pop(conversation_id, None)
        return _drained_input(entry) if entry is not None else None


@_reports_depth
def resolve_oldest(
    conversation_id: str, *, hold: bool = False, only_if_alone: bool = False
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
    :param only_if_alone: Guess only when exactly one live entry is queued. With
        several saved inputs awaiting their echoes, an echo that matches none of
        them by text can't be placed by position: echoes may come late, early or
        never, so any guess settles the wrong input in some ordering.
    :returns: The drained :class:`DrainedInput`, or ``None`` when no
        entry was pending, or only held or interrupted ones remain.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        # Insertion order = FIFO; the first live, unheld key is the oldest entry.
        live = [pid for pid, entry in entries.items() if not entry.held and not entry.interrupted]
        if not live or (only_if_alone and len(live) > 1):
            return None
        oldest_id = live[0]
        entry = entries[oldest_id]
        if hold:
            entry.held = True
        else:
            entries.pop(oldest_id)
            if not entries:
                _pending.pop(conversation_id, None)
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


@_reports_drops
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
        _evict_stale_locked(conversation_id, _now())
        return [
            pending_id
            for pending_id, entry in _pending.get(conversation_id, {}).items()
            if not entry.held
        ]


@_reports_depth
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


@_reports_depth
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
        framework_notes=drained.framework_notes,
    )
    with _lock:
        entries = _pending.get(conversation_id, {})
        current = entries.get(drained.pending_id)
        if current is not None:
            current.held = False
            return
        _pending[conversation_id] = {drained.pending_id: entry, **entries}


@_reports_depth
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
            _pending.pop(conversation_id, None)


def attach_framework_note(conversation_id: str, pending_id: str, *notes: str) -> None:
    """Remember a queued message's hidden context, in each form its echo may carry it."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None:
            entry.framework_notes = tuple(dict.fromkeys(note for note in notes if note))


def without_framework_note(text: str, note: str, *, attachments: int = 0) -> str | None:
    """
    A mirrored prompt's whitespace-collapsed text before the note appended to it.

    Anything after the note, such as other hidden context, goes too.

    :param text: Mirrored transcript text, e.g. ``"hi\nQueue: 2 waiting."``.
    :param note: The hidden context sent with the message, e.g. ``"Queue: 2 waiting."``.
    :param attachments: File blocks on the queued message, whose generated
        marker lines lead the mirror.
    :returns: The text before the note, e.g. ``"hi"``, or ``None`` when the
        mirror doesn't carry the note after some text.
    """
    if attachments:
        text = _strip_generated_markers(text, attachments)
    collapsed, collapsed_note = _collapse_whitespace(text), _collapse_whitespace(note)
    if not collapsed_note:
        return None
    cut = collapsed.rfind(f" {collapsed_note}")
    return collapsed[:cut] if cut > 0 else None


def strip_framework_notes(
    content: list[dict[str, Any]], notes: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Mirrored content with the first of *notes* it carries cut out, longest form first."""
    for note in sorted(notes, key=len, reverse=True):
        stripped = strip_framework_note(content, note)
        if stripped is not content:
            return stripped
    return content


def strip_framework_note(content: list[dict[str, Any]], note: str) -> list[dict[str, Any]]:
    """Mirrored content with the appended note, and anything after it, cut from its text."""
    collapsed_note = _collapse_whitespace(note)
    for index in range(len(content) - 1, -1, -1):
        block = content[index]
        text = block.get("text") if isinstance(block, dict) else None
        if not isinstance(text, str):
            continue
        cut = text.rfind(note.strip())
        if cut < 0:
            # Whitespace differs from what was sent: compare collapsed.
            collapsed = _collapse_whitespace(text)
            cut_collapsed = collapsed.rfind(collapsed_note) if collapsed_note else -1
            if cut_collapsed < 0:
                return content
            kept = collapsed[:cut_collapsed].rstrip()
        else:
            kept = text[:cut].rstrip()
        return [*content[:index], {**block, "text": kept}, *content[index + 1 :]]
    return content


def mirror_matches_content(text: str, content: list[dict[str, Any]]) -> bool:
    """
    Whether a transcript mirror ``text`` is the message ``content`` was sent as.

    Uses the same rules as :func:`resolve_matching_text`: whitespace collapsed,
    and the executor's generated attachment marker lines ignored.

    :param text: The mirrored user message text.
    :param content: A saved input's content blocks.
    """
    expected = _collapse_whitespace(_content_text(content))
    if not expected:
        return False
    if _collapse_whitespace(text) == expected:
        return True
    attachments = _attachment_count(content)
    return bool(attachments) and (
        _collapse_whitespace(_strip_generated_markers(text, attachments)) == expected
    )


@_reports_depth
def resolve_matching_text(
    conversation_id: str,
    text: str,
    *,
    hold: bool = False,
    shell_command: bool = False,
    claude_commands: bool = False,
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

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param text: User-message text mirrored from the native transcript.
    :param shell_command: Match a command without its ``!`` prefix and leave
        all older inputs queued; shell mirrors cannot establish prompt loss.
    :param claude_commands: The session runs Claude Code, so its own commands
        (``!`` shell commands and bare exit words) are not known lost either
        when a later match jumps over them; see :func:`_is_command_entry`.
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
    exact_needle = _collapse_whitespace(text)
    if not exact_needle:
        return MatchedDrain(matched=None, skipped=[])
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        entries = _pending.get(conversation_id)
        if entries is None:
            return MatchedDrain(matched=None, skipped=[])
        ordered = [(pid, entry) for pid, entry in entries.items() if not entry.held]
        texts = [
            _shell_command_text(entry.content)
            if shell_command
            else _collapse_whitespace(_content_text(entry.content))
            for _pid, entry in ordered
        ]
        # Two passes. An exact (whitespace-collapsed) match first, so two
        # messages that differ only in a marker-like phrase the person typed
        # at the front stay distinct. Then, for entries carrying attachments:
        # the executor pastes one generated marker line per file block ahead
        # of the text, so drop exactly that many from the mirror and compare
        # with the entry's own text — typed marker-like text still counts.
        interrupted = [entry.interrupted for _pid, entry in ordered]
        match_index = _first_match(texts, exact_needle, interrupted)
        match_method = "normalized_text"
        if match_index is None:
            match_method = "attachment_normalized_text"
            marker_matches: list[int] = []
            for index, (_pid, entry) in enumerate(ordered):
                attachments = 0 if shell_command else _attachment_count(entry.content)
                if attachments == 0 or not texts[index]:
                    continue
                if (
                    _collapse_whitespace(_strip_generated_markers(text, attachments))
                    == texts[index]
                ):
                    marker_matches.append(index)
            match_index = _prefer_live(marker_matches, interrupted)
        matched_note: str | None = None
        if match_index is None and not shell_command:
            # Claude appends a prompt's hidden context to it when the prompt waits
            # behind a busy turn, so the echo can end with the note sent alongside.
            # Its one hidden-context slot serves whichever waiting prompt it reads
            # first, so that may carry the note of a message queued after it.
            match_method = "framework_note_text"
            queued_notes = tuple(
                dict.fromkeys(note for entry in entries.values() for note in entry.framework_notes)
            )
            notes_found: dict[int, str] = {}
            for index, (_pid, entry) in enumerate(ordered):
                if not texts[index]:
                    continue
                attachments = _attachment_count(entry.content)
                for note in dict.fromkeys((*entry.framework_notes, *queued_notes)):
                    if without_framework_note(text, note, attachments=attachments) == texts[index]:
                        notes_found[index] = note
                        break
            match_index = _prefer_live(list(notes_found), interrupted)
            matched_note = None if match_index is None else notes_found[match_index]
        if match_index is None:
            return MatchedDrain(matched=None, skipped=[])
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
            _pending.pop(conversation_id, None)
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
        matched = _drained_input(matched_entry)
        if matched_note is not None and matched_note not in matched.framework_notes:
            # The mirror strips the note its echo really carried.
            matched = replace(matched, framework_notes=(matched_note, *matched.framework_notes))
        return MatchedDrain(
            matched=matched,
            match_method=match_method,
            skipped=lost,
            uncertain=uncertain,
        )


@_reports_drops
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
        _evict_stale_locked(conversation_id, _now())
        return any(not entry.interrupted for entry in _pending.get(conversation_id, {}).values())


@_reports_drops
def snapshot_for(conversation_id: str, *, with_times: bool = False) -> list[dict[str, Any]]:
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
    not redraw a bubble the web client already cleared. The native request-phase
    policy hook (``routes_hooks``) also reads this as "a web prompt is in
    flight", so a cancelled entry does not exempt a later prompt from its gate.

    :param conversation_id: Conversation/session id to query, e.g.
        ``"conv_abc123"``.
    :param with_times: Add ``"created_at"``, when the message was queued in unix
        seconds, to each entry whose queue time is known.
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
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        entries = _pending.get(conversation_id)
        if entries is None:
            return []
        return [
            {
                "pending_id": entry.pending_id,
                "content": copy.deepcopy(entry.content),
                **({"created_by": entry.created_by} if entry.created_by is not None else {}),
                **(
                    {"created_at": entry.input_enqueued_at_ms // 1000}
                    if with_times and entry.input_enqueued_at_ms is not None
                    else {}
                ),
            }
            for entry in entries.values()
            if not entry.interrupted
        ]


@dataclass(frozen=True)
class Outstanding:
    """A message handed on for a session that the agent hasn't taken in yet."""

    pending_id: str
    created_by: str | None
    from_peer: bool
    created_at: float


@_reports_drops
def outstanding(conversation_id: str) -> list[Outstanding]:
    """
    The session's messages still waiting for its agent, oldest first.

    Peer messages are the ones whose sender session was noted with
    :func:`note_sender`; held and interrupted entries are left out.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        entries = _pending.get(conversation_id)
        if entries is None:
            return []
        # Entries keep a monotonic clock; callers compare wall-clock times.
        offset = time.time() - _now()
        return [
            Outstanding(
                pending_id=entry.pending_id,
                created_by=entry.created_by,
                from_peer=_senders.get((conversation_id, entry.pending_id)) is not None,
                created_at=entry.created_at + offset,
            )
            for entry in entries.values()
            if not entry.interrupted and not entry.held
        ]


def _drained_input(entry: _Entry) -> DrainedInput:
    """Copy a pending entry into the public drained shape."""
    return DrainedInput(
        pending_id=entry.pending_id,
        content=copy.deepcopy(entry.content),
        created_by=entry.created_by,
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
        framework_notes=entry.framework_notes,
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
    text = _collapse_whitespace(_content_text(entry.content))
    if text.startswith("/"):
        return True
    return claude_commands and (text.startswith("!") or text.lower() in _CLAUDE_EXIT_WORDS)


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


@_reports_depth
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


# What became of recently queued messages, and who sent the peer messages among them,
# so a sender can check a ``pending_id`` and hear when a message never arrived. In
# memory like the queue: a server restart forgets them, and a lookup then says unknown.
DELIVERED = "delivered"
NOT_DELIVERED = "not_delivered"
_OUTCOME_TTL_S = 6 * 60 * 60
_OUTCOMES_MAX = 4096


@dataclass(frozen=True)
class _Outcome:
    status: str
    at: float
    reason: str | None


@dataclass(frozen=True)
class UndeliveredMessage:
    """A peer message settled as not delivered, for telling its sender."""

    conversation_id: str
    pending_id: str
    sender_session_id: str
    sender_user_id: str | None
    reason: str | None


@dataclass(frozen=True)
class _Sender:
    session_id: str
    user_id: str | None
    at: float


_outcomes: WorkspaceScopedCache[tuple[str, str], _Outcome] = WorkspaceScopedCache()
_senders: WorkspaceScopedCache[tuple[str, str], _Sender] = WorkspaceScopedCache()
# Called when a message a session sent is settled as not delivered. Set by the server.
UndeliveredListener = Callable[[UndeliveredMessage], None]
_undelivered_listener: UndeliveredListener | None = None


def set_undelivered_listener(listener: UndeliveredListener | None) -> None:
    """Install (or clear) the callback that tells a sender its message never arrived."""
    global _undelivered_listener
    _undelivered_listener = listener


def _trim_locked(cache: WorkspaceScopedCache[tuple[str, str], Any], now: float) -> None:
    """Drop expired records, then the oldest ones beyond the cap."""
    # Oldest first, so the scan stops at the first record still fresh.
    snapshot = cache.keys()
    for key in snapshot:
        value = cache.get(key)
        if value is not None and now - value.at <= _OUTCOME_TTL_S:
            break
        cache.pop(key, None)
    keys = cache.keys()
    for key in keys[: max(len(keys) - _OUTCOMES_MAX, 0)]:
        cache.pop(key, None)


def note_sender(
    conversation_id: str,
    pending_id: str,
    sender_session_id: str,
    sender_user_id: str | None,
) -> None:
    """
    Remember the session the server verified as a queued peer message's sender.

    When the message was already settled as not delivered, the sender hears now.

    :param conversation_id: The receiving session, e.g. ``"conv_abc123"``.
    :param pending_id: The id the send returned, e.g. ``"pending_a1b2c3"``.
    :param sender_session_id: The sending session, e.g. ``"conv_def456"``.
    :param sender_user_id: The sessions' owner, who the notice is sent as.
    """
    key = (conversation_id, pending_id)
    now = _now()
    sender = _Sender(session_id=sender_session_id, user_id=sender_user_id, at=now)
    with _lock:
        outcome = _outcomes.get(key)
        if outcome is None or outcome.status != NOT_DELIVERED:
            # Re-inserted, so the records stay in age order for trimming.
            _senders.pop(key, None)
            _senders[key] = sender
            _trim_locked(_senders, now)
            return
    _tell_sender(conversation_id, pending_id, sender, outcome.reason)


def record_outcome(
    conversation_id: str, pending_id: str, status: str, reason: str | None = None
) -> None:
    """
    Record that a queued message reached its harness, or never will.

    A not-delivered peer message tells its sender once.

    :param conversation_id: The receiving session.
    :param pending_id: The settled message's id.
    :param status: :data:`DELIVERED` or :data:`NOT_DELIVERED`.
    :param reason: Short cause code for a message that was not delivered.
    """
    key = (conversation_id, pending_id)
    now = _now()
    sender: _Sender | None = None
    with _lock:
        _outcomes.pop(key, None)
        _outcomes[key] = _Outcome(status=status, at=now, reason=reason)
        _trim_locked(_outcomes, now)
        if status == NOT_DELIVERED:
            sender = _senders.pop(key, None)
    if sender is not None:
        _tell_sender(conversation_id, pending_id, sender, reason)


def _tell_sender(
    conversation_id: str, pending_id: str, sender: _Sender, reason: str | None
) -> None:
    listener = _undelivered_listener
    if listener is None:
        return
    message = UndeliveredMessage(
        conversation_id=conversation_id,
        pending_id=pending_id,
        sender_session_id=sender.session_id,
        sender_user_id=sender.user_id,
        reason=reason,
    )
    try:
        listener(message)
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not tell session %s that its message %s was not delivered",
            sender.session_id,
            pending_id,
            extra={"session_id": conversation_id},
        )


def delivery_status(conversation_id: str, pending_id: str) -> dict[str, Any]:
    """
    What became of a queued message, as far as this server process knows.

    :param conversation_id: The receiving session.
    :param pending_id: The id the send returned.
    :returns: ``{"status": "queued", "stage": ...}`` while it waits,
        ``{"status": "delivered" | "not_delivered", ...}`` once settled, or
        ``{"status": "unknown"}`` when this process has no record of it (too old,
        another server process, or a restart since).
    """
    now = _now()
    with _lock:
        _evict_stale_locked(conversation_id, now)
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None:
            return {"status": "queued", "stage": entry.last_delivery_stage}
        outcome = _outcomes.get((conversation_id, pending_id))
    if outcome is None or now - outcome.at > _OUTCOME_TTL_S:
        return {"status": "unknown"}
    result: dict[str, Any] = {
        "status": outcome.status,
        "settled_seconds_ago": int(now - outcome.at),
    }
    if outcome.reason:
        result["reason"] = outcome.reason
    return result


def reset_for_tests() -> None:
    """
    Clear the entire index. For test isolation only.

    The index is process-global; a leaked entry would change the replay
    behavior of a later test. Not for production callers — there is no
    legitimate runtime use case for wiping it.
    """
    with _lock:
        _pending.clear()
        _outcomes.clear()
        _senders.clear()
        _dropped.clear()
