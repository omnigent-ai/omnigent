"""In-process index of currently outstanding elicitation requests.

Lets the Omnigent server answer "which sessions have a pending approval
prompt?" without scanning per-session state or persisting elicitation
rows. The index is the *sidebar's* view of pending state — it lives
alongside the underlying parked awaiter (a runner-side Future or a
server-side ``_harness_elicitation_registry`` Future) and shares its
lifecycle: when the Omnigent process dies, both the index and every parked
awaiter die together, so the index cannot diverge from the underlying
state into "phantom" pending rows.

The index is populated automatically by
:func:`omnigent.runtime.session_stream.publish` whenever a
``response.elicitation_request`` event passes through (server-emitted
policy elicitations, the claude-native PermissionRequest hook, and
runner-originated elicitations relayed by ``_relay_runner_stream``
all funnel through that single chokepoint). It is decremented either
by the approval-dispatch path on ``POST /v1/sessions/{id}/events``
when an ``approval`` verdict arrives, or by a
``response.elicitation_resolved`` event from the runner when its own
Future timed out or was cancelled without a UI verdict.

The index also stores the full event payload (not just the id) so
``GET /v1/sessions/{id}`` can replay outstanding prompts into the
UI's chat blocks on cold load — the SSE stream itself has no replay,
so an elicitation emitted before the user opened the chat would
otherwise render as nothing.

Limitations:

* In-memory only; multi-replica Omnigent deploys would each see their own
  slice. This matches the existing ``_harness_elicitation_registry``
  constraint — when a shared backplane is added for the registry,
  this index should be wired through the same backplane.
* Events emitted before the Omnigent server starts (e.g. between turns,
  with the session_stream having dropped them) are not tracked,
  same as every other AP-server-side in-memory state.
"""

from __future__ import annotations

import contextvars
import copy
import json
import logging
import math
import random
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import ErrorCode, OmnigentError

_logger = logging.getLogger(__name__)

# Per-conversation mapping of outstanding elicitation_id → original
# event payload. Storing the full event (not just the id) lets
# ``GET /v1/sessions/{id}`` replay the prompt into the UI on cold
# load. Populated by ``record_publish`` on
# ``response.elicitation_request``; drained by ``resolve`` (called
# directly from the approval-dispatch path, or via ``record_publish``
# when a ``response.elicitation_resolved`` event flows through the
# SSE chokepoint). Empty inner dicts are popped eagerly so
# :func:`count_for` doesn't see stale keys.
_pending: WorkspaceScopedCache[str, dict[str, dict[str, Any]]] = WorkspaceScopedCache()
_answer_generations: WorkspaceScopedCache[tuple[str, str], str] = WorkspaceScopedCache()


@dataclass(frozen=True)
class _AnswerClaim:
    router: bool
    released: threading.Event = field(default_factory=threading.Event)
    completion: Future[None] = field(default_factory=Future)


_answer_claims: WorkspaceScopedCache[tuple[str, str], _AnswerClaim] = WorkspaceScopedCache()
_answer_attempts: WorkspaceScopedCache[tuple[str, str], str] = WorkspaceScopedCache()

# Prompt ids whose JSON form is longer than this are never listed in a feed
# page, so one id can't outgrow a page's size budget or its continuation
# cursor; non-ASCII and control characters are escaped, so this bounds the
# encoded size and not just the character count.
FEED_PROMPT_ID_MAX_CHARS = 512


def feed_listable(elicitation_id: str) -> bool:
    """Whether a prompt id is small enough, JSON-encoded, to list in a feed page."""
    return (
        len(elicitation_id) <= FEED_PROMPT_ID_MAX_CHARS
        and len(json.dumps(elicitation_id)) <= FEED_PROMPT_ID_MAX_CHARS
    )


# Skip-list levels need no unpredictability, only independence per id.
_skip_levels = random.Random()


class _SkipNode:
    __slots__ = ("forward", "value")

    def __init__(self, value: str, level: int) -> None:
        self.value = value
        self.forward: list[_SkipNode | None] = [None] * level


class _SortedIds:
    """
    Sorted unique ids in a skip list.

    Adding, dropping or finding an id takes an expected logarithmic number of
    steps and moves no other entry, so publication stays cheap however many
    prompts are pending.
    """

    _MAX_LEVEL = 32

    __slots__ = ("_head", "_level", "_size")

    def __init__(self) -> None:
        self._head = _SkipNode("", self._MAX_LEVEL)
        self._level = 1
        self._size = 0

    def __bool__(self) -> bool:
        return self._size > 0

    def __len__(self) -> int:
        return self._size

    def _predecessors(self, value: str, *, inclusive: bool = True) -> list[_SkipNode]:
        """Per level, the last node before *value* (or, not *inclusive*, at or before it)."""
        update = [self._head] * self._MAX_LEVEL
        node = self._head
        for level in range(self._level - 1, -1, -1):
            after = node.forward[level]
            while after is not None and (
                after.value < value if inclusive else after.value <= value
            ):
                node = after
                after = node.forward[level]
            update[level] = node
        return update

    def add(self, value: str) -> None:
        update = self._predecessors(value)
        found = update[0].forward[0]
        if found is not None and found.value == value:
            return
        level = 1
        while level < self._MAX_LEVEL and _skip_levels.random() < 0.25:
            level += 1
        self._level = max(self._level, level)
        node = _SkipNode(value, level)
        for index in range(level):
            node.forward[index] = update[index].forward[index]
            update[index].forward[index] = node
        self._size += 1

    def discard(self, value: str) -> None:
        update = self._predecessors(value)
        found = update[0].forward[0]
        if found is None or found.value != value:
            return
        for index, after in enumerate(found.forward):
            if update[index].forward[index] is found:
                update[index].forward[index] = after
        while self._level > 1 and self._head.forward[self._level - 1] is None:
            self._level -= 1
        self._size -= 1

    def page(self, start: str | None, *, inclusive: bool, limit: int) -> tuple[list[str], bool]:
        """Up to *limit* ids from *start* on, and whether later ones were left out."""
        node = (
            self._head.forward[0]
            if start is None
            else self._predecessors(start, inclusive=inclusive)[0].forward[0]
        )
        ids: list[str] = []
        while node is not None and len(ids) < limit:
            ids.append(node.value)
            node = node.forward[0]
        return ids, node is not None


# Each pending session's root conversation, recorded by the ancestor mirror so a
# snapshot can skip other trees' sessions unread. Dropped with the session's
# ``_pending`` entry.
_roots: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# The pending sessions recorded under each root, sorted, so a tree's feed pages
# through its own sessions without scanning the replica's. Kept with ``_roots``.
_root_members: WorkspaceScopedCache[str, _SortedIds] = WorkspaceScopedCache()
# Each session's own prompt ids, sorted, so its feed pages past the copies
# mirrored in from descendants without reading them. Ids that aren't
# feed_listable are left out. Kept with ``_pending``.
_owned_ids: WorkspaceScopedCache[str, _SortedIds] = WorkspaceScopedCache()
# Absence from the pending index is not proof of confirmation. Keep recent
# resolution evidence for polling clients, bounded across all workspaces.
_native_resolutions: WorkspaceScopedCache[tuple[str, str], Literal["unanswered", "confirmed"]] = (
    WorkspaceScopedCache(lambda: LRUCache(maxsize=4096))
)
# Per-session pending revision: a value that changes on every park and every
# resolve, including a resolve followed by a re-park inside one stream tick,
# where the count alone reads the same. Clients key their snapshot on it.
_revisions: WorkspaceScopedCache[str, int] = WorkspaceScopedCache(lambda: LRUCache(maxsize=4096))
# The last revision handed out, so revisions are strictly increasing in this
# process. Microseconds keep them below 2**53, so a JavaScript client stores
# them exactly, and the wall-clock base keeps them unique across restarts.
_last_revision = 0
_lock = threading.Lock()

# Optional observer (``subagent_block_notifier``) run synchronously on every
# tracked event — must be cheap + non-blocking. ``None`` (runner, tests) skips it.
_observer: Callable[[str, dict[str, Any]], None] | None = None
_observer_revision: contextvars.ContextVar[int] = contextvars.ContextVar(
    "pending_observer_revision", default=0
)


def observer_revision() -> int:
    """Return the revision captured by the current observer notification."""
    return _observer_revision.get()


def set_elicitation_observer(
    observer: Callable[[str, dict[str, Any]], None] | None,
) -> Callable[[str, dict[str, Any]], None] | None:
    """
    Register (or clear) the elicitation-event observer.

    :param observer: Callback invoked as ``observer(conversation_id,
        event)`` for every ``response.elicitation_request`` and
        ``response.elicitation_resolved`` event passing through
        :func:`record_publish`. Pass ``None`` to clear (e.g. test
        teardown). Replaces any previously registered observer.
    :returns: The previously registered observer, for scoped restoration.
    """
    global _observer
    previous = _observer
    _observer = observer
    return previous


# Optional per-session count sink, fired with the new count whenever the
# index changes. The server wires it to persist the count on the
# conversation row so replicas that don't hold this session's runner
# tunnel still show parked approvals. Must be cheap + non-blocking.
_count_persist_hook: Callable[[str, int], None] | None = None
_count_notification_revision: contextvars.ContextVar[int] = contextvars.ContextVar(
    "pending_count_notification_revision", default=0
)


def set_count_persist_hook(hook: Callable[[str, int], None] | None) -> None:
    """
    Register (or clear) the pending-count persist hook.

    :param hook: Callback invoked as ``hook(conversation_id, count)``
        after an index mutation, with the session's outstanding count.
        Pass ``None`` to clear.
    """
    global _count_persist_hook
    _count_persist_hook = hook


def count_notification_revision() -> int:
    """Return the index revision of the current count callback, or 0 outside one."""
    return _count_notification_revision.get()


def _notify_count_hook(conversation_id: str, count: int, revision: int) -> None:
    """Fire the count callback outside the index lock with its captured revision."""
    hook = _count_persist_hook
    if hook is not None:
        token = _count_notification_revision.set(revision)
        try:
            hook(conversation_id, count)
        finally:
            _count_notification_revision.reset(token)


# Optional per-prompt change sink, fired once when a session's own prompt opens
# and once when it resolves. Ancestor mirror copies are skipped, so each prompt
# is reported against the session that owns it. Must be cheap + non-blocking.
PromptChangeHook = Callable[[str, str, bool, Mapping[str, Any] | None], None]
_prompt_change_hook: PromptChangeHook | None = None


def set_prompt_change_hook(hook: PromptChangeHook | None) -> PromptChangeHook | None:
    """
    Register (or clear) the per-prompt change hook.

    Unlike :func:`set_count_persist_hook`, which reports only how many prompts a
    session has, this reports which prompt changed, so a consumer can keep its
    own durable record of open prompts.

    :param hook: Callback invoked as ``hook(session_id, prompt_id, pending,
        payload)``: ``pending=True`` with a copy of the request event when a
        prompt opens or is re-published, ``pending=False`` with ``None`` when it
        resolves. Exceptions are logged and swallowed. Pass ``None`` to clear.
        Calls run after the index lock is released and carry no revision, so
        concurrent changes to one prompt can arrive out of order; a consumer
        that needs the current state rechecks :func:`identity_for`.
    :returns: The previously registered hook, for scoped restoration.
    """
    global _prompt_change_hook
    previous = _prompt_change_hook
    _prompt_change_hook = hook
    return previous


def _is_owned_by(conversation_id: str, event: Mapping[str, Any] | None) -> bool:
    """Whether *event* is the session's own prompt rather than a descendant's mirror."""
    if event is None:
        return False
    params = event.get("params")
    target = params.get("target_session_id") if isinstance(params, Mapping) else None
    return target in (None, conversation_id)


def _notify_prompt_hook(
    conversation_id: str,
    elicitation_id: str,
    pending: bool,
    event: Mapping[str, Any] | None,
) -> None:
    """Fire the prompt change hook outside the index lock, never failing the publish."""
    hook = _prompt_change_hook
    if hook is None:
        return
    try:
        hook(conversation_id, elicitation_id, pending, copy.deepcopy(event) if pending else None)
    except Exception:
        _logger.exception("pending prompt change hook failed for %s", conversation_id)


def _same_bounded_params(left: Any, right: Any) -> bool:
    """Treat unprovable equality as a new opening, without walking unrestricted payloads."""
    pending = [(left, right, 0)]
    nodes, text = 512, 8192
    while pending:
        first, second, depth = pending.pop()
        nodes -= 1
        if nodes < 0 or depth > 16 or type(first) is not type(second):
            return False
        if first is second:
            continue
        if isinstance(first, dict):
            if len(first) != len(second) or 2 * len(first) + len(pending) > nodes:
                return False
            nodes -= len(first)
            for key, value in first.items():
                if not isinstance(key, str) or len(key) > text:
                    return False
                text -= len(key)
                if key not in second:
                    return False
                pending.append((value, second[key], depth + 1))
        elif isinstance(first, list):
            if len(first) != len(second) or len(first) + len(pending) > nodes:
                return False
            pending.extend((a, b, depth + 1) for a, b in zip(first, second, strict=True))
        elif isinstance(first, str):
            if len(first) != len(second) or len(first) > text:
                return False
            text -= len(first)
            if first != second:
                return False
        elif first is None or isinstance(first, (bool, int, float)):
            if isinstance(first, int) and first.bit_length() > 1024:
                return False
            if first != second:
                return False
        else:
            return False
    return True


def record_publish(
    conversation_id: str,
    event: dict[str, Any],
    *,
    condition: Callable[[dict[str, Any] | None], bool] | None = None,
) -> bool:
    """
    Update the index when an SSE event is published.

    Acts on two event types and silently ignores every other type —
    the function sits on the hot publish path so unrelated events
    must pay only one dict-key lookup.

    * ``response.elicitation_request`` — add the elicitation id +
      full event payload to the index. The payload is what
      :func:`snapshot_for` replays into ``GET /v1/sessions/{id}``
      so the UI can render the ApprovalCard on cold load.
    * ``response.elicitation_resolved`` — drop the elicitation id
      from the index. Used by the runner to clear an entry when
      its own ``_pending_approvals`` Future timed out or was
      cancelled without a UI verdict; same effect as
      :func:`resolve` but routed through the SSE chokepoint so the
      Omnigent server picks it up via ``_relay_runner_stream`` without
      a separate out-of-band signal.

    Idempotent on both event types — adds use a dict assignment
    (re-publishing the same id overwrites the payload) and drops are
    no-ops for unknown ids.

    After updating the index, a registered observer (if any — see
    :func:`set_elicitation_observer`) is notified with the same
    ``(conversation_id, event)`` so cross-session consumers (the
    parent-wake notifier) can react without re-deriving the event type.

    :param conversation_id: Conversation/session id the event was
        published on, e.g. ``"conv_abc123"``.
    :param event: The event dict as passed to
        :func:`omnigent.runtime.session_stream.publish`. Reads
        ``event["type"]`` to dispatch and ``event["elicitation_id"]``
        for both event types.
    :param condition: Optional bounded predicate on the current pending event,
        checked under the mutation lock. It must not mutate or publish.
    :returns: False when the condition refused the event; True otherwise.
    """
    event_type = event.get("type")
    if event_type == "response.elicitation_request":
        elicitation_id = event.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            return True
        key = (conversation_id, elicitation_id)
        with _lock:
            previous = _pending.get(conversation_id, {}).get(elicitation_id)
            tracked = key in _answer_generations or key in _answer_attempts
        # Ordinary publication pays no payload-comparison cost, including with Factory off.
        same_opening = (
            tracked
            and previous is not None
            and _same_bounded_params(previous.get("params"), event.get("params"))
        )
        with _lock:
            current = _pending.get(conversation_id, {}).get(elicitation_id)
            if condition is not None and not condition(current):
                return False
            if not same_opening or current is not previous:
                # Changed or unbounded parameters require a fresh router read; an old answer
                # must not carry into an opening that cannot be proved identical.
                _answer_generations.pop((conversation_id, elicitation_id), None)
                _answer_attempts.pop((conversation_id, elicitation_id), None)
            ids = _pending.setdefault(conversation_id, {})
            ids[elicitation_id] = event
            _track_owned_locked(
                conversation_id,
                elicitation_id,
                owned=_is_owned_by(conversation_id, event) and feed_listable(elicitation_id),
            )
            _native_resolutions.pop((conversation_id, elicitation_id), None)
            revision = _bump_revision_locked(conversation_id)
            count = len(ids)
        _notify_count_hook(conversation_id, count, revision)
        if _is_owned_by(conversation_id, event):
            _notify_prompt_hook(conversation_id, elicitation_id, True, event)
        _notify_observer(conversation_id, event, revision)
        return True
    if event_type == "response.elicitation_resolved":
        elicitation_id = event.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            return True
        with _lock:
            current = _pending.get(conversation_id, {}).get(elicitation_id)
            if condition is not None and not condition(current):
                return False
            key = (conversation_id, elicitation_id)
            pending = _pending.get(conversation_id, {}).get(elicitation_id, {})
            params = pending.get("params")
            if (
                isinstance(params, dict) and params.get("native_delivery")
            ) or key in _native_resolutions:
                _native_resolutions[key] = (
                    "unanswered" if event.get("reason") == "unanswered" else "confirmed"
                )
            count, revision, removed = _resolve_locked(conversation_id, elicitation_id)
        if removed:
            _notify_count_hook(conversation_id, count, revision)
            if _is_owned_by(conversation_id, current):
                _notify_prompt_hook(conversation_id, elicitation_id, False, None)
        _notify_observer(conversation_id, event, revision)
    return True


def _notify_observer(conversation_id: str, event: dict[str, Any], revision: int) -> None:
    """
    Invoke the registered elicitation observer, if any.

    Read the module-global once into a local so a concurrent
    :func:`set_elicitation_observer` clearing it cannot turn the call
    into a ``None`` dereference between the check and the call.

    :param conversation_id: Conversation/session id the event was
        published on, e.g. ``"conv_abc123"``.
    :param event: The elicitation request/resolved event dict.
    :returns: None.
    """
    observer = _observer
    if observer is not None:
        token = _observer_revision.set(revision)
        try:
            observer(conversation_id, event)
        finally:
            _observer_revision.reset(token)


def _resolve_locked(conversation_id: str, elicitation_id: str) -> tuple[int, int, bool]:
    """Remove one request while the registry lock is held."""
    ids = _pending.get(conversation_id)
    removed = ids is not None and ids.pop(elicitation_id, None) is not None
    _track_owned_locked(conversation_id, elicitation_id, owned=False)
    _answer_generations.pop((conversation_id, elicitation_id), None)
    _answer_attempts.pop((conversation_id, elicitation_id), None)
    count = len(ids) if ids is not None else 0
    if ids is not None and not ids:
        _pending.pop(conversation_id, None)
        _set_root_locked(conversation_id, None)
    revision = (
        _bump_revision_locked(conversation_id) if removed else _revisions.get(conversation_id, 0)
    )
    return count, revision, removed


def _track_owned_locked(conversation_id: str, elicitation_id: str, *, owned: bool) -> None:
    """Add or drop one of a session's own prompt ids. Call with ``_lock`` held."""
    if owned:
        ids = _owned_ids.get(conversation_id)
        if ids is None:
            ids = _SortedIds()
            _owned_ids[conversation_id] = ids
        ids.add(elicitation_id)
        return
    ids = _owned_ids.get(conversation_id)
    if ids is not None:
        ids.discard(elicitation_id)
        if not ids:
            _owned_ids.pop(conversation_id, None)


def _set_root_locked(conversation_id: str, root_conversation_id: str | None) -> None:
    """Record, move or drop a pending session's root. Call with ``_lock`` held."""
    previous = _roots.pop(conversation_id, None)
    if previous is not None:
        members = _root_members.get(previous)
        if members is not None:
            members.discard(conversation_id)
            if not members:
                _root_members.pop(previous, None)
    if root_conversation_id is not None:
        _roots[conversation_id] = root_conversation_id
        members = _root_members.get(root_conversation_id)
        if members is None:
            members = _SortedIds()
            _root_members[root_conversation_id] = members
        members.add(conversation_id)


def resolve(conversation_id: str, elicitation_id: str) -> None:
    """
    Drop an outstanding elicitation from the index.

    Called by the approval-dispatch path once a verdict has been
    accepted (regardless of which downstream awaiter — runner
    workflow or server-side ``_harness_elicitation_registry``
    Future — receives the verdict). Also called by
    :func:`record_publish` when a
    ``response.elicitation_resolved`` event passes through. The
    decrement here is the sidebar's signal that the session no
    longer needs attention.

    Idempotent: removing an id that isn't tracked is a no-op (the
    approval dispatch path may resolve an id whose publish landed
    on a different replica, or whose tracking failed validation).
    Empty conversation entries are popped so :func:`count_for`
    returns ``0`` cleanly without leaving stale keys.

    :param conversation_id: Conversation/session id the verdict
        was dispatched against, e.g. ``"conv_abc123"``.
    :param elicitation_id: The elicitation correlation id from the
        approval payload, e.g. ``"elicit_abc123"``.
    """
    with _lock:
        current = _pending.get(conversation_id, {}).get(elicitation_id)
        count, revision, removed = _resolve_locked(conversation_id, elicitation_id)
    if removed:
        _notify_count_hook(conversation_id, count, revision)
        if _is_owned_by(conversation_id, current):
            _notify_prompt_hook(conversation_id, elicitation_id, False, None)
        _notify_observer(
            conversation_id,
            {"type": "response.elicitation_resolved", "elicitation_id": elicitation_id},
            revision,
        )


def count_for(conversation_id: str) -> int:
    """
    Return the number of outstanding elicitations for one session.

    :param conversation_id: Conversation/session id to query,
        e.g. ``"conv_abc123"``.
    :returns: Count of outstanding elicitations; ``0`` when the
        session has none tracked.
    """
    with _lock:
        ids = _pending.get(conversation_id)
        return len(ids) if ids is not None else 0


def _bump_revision_locked(conversation_id: str) -> int:
    """
    Give a session a new pending revision. Call with ``_lock`` held.

    :param conversation_id: Session whose outstanding prompts just changed.
    :returns: The new revision.
    """
    global _last_revision
    _last_revision = max(_last_revision + 1, time.time_ns() // 1000)
    _revisions[conversation_id] = _last_revision
    return _last_revision


def revision_for(conversation_id: str) -> int:
    """
    Return the session's pending revision.

    The value changes on every park and resolve and never repeats within a
    process. It is kept after the last prompt resolves, so a drop to zero is
    itself a change a client can see. This is per server process: a session
    served by another replica has its own revisions.

    :param conversation_id: Conversation/session id to query,
        e.g. ``"conv_abc123"``.
    :returns: The revision, or ``0`` when the session has never had a prompt
        in this process (or its entry aged out of the bounded cache).
    """
    with _lock:
        return _revisions.get(conversation_id, 0)


def revisions_for(conversation_ids: list[str]) -> dict[str, int]:
    """
    Batch lookup of pending revisions, as :func:`revision_for` for many sessions.

    :param conversation_ids: Conversation/session ids to query,
        e.g. ``["conv_abc123", "conv_def456"]``.
    :returns: Mapping from each input id to its revision; ``0`` when unknown.
    """
    with _lock:
        return {conv_id: _revisions.get(conv_id, 0) for conv_id in conversation_ids}


def counts_and_revisions_for(
    conversation_ids: list[str],
) -> tuple[dict[str, int], dict[str, int]]:
    """
    Read pending counts and revisions in one locked pass, so they describe the same moment.

    Reading them separately could pair a count from before a park with the
    revision from after it, and a client would keep the old count.

    :param conversation_ids: Conversation/session ids to query.
    :returns: ``(counts, revisions)``, each mapping every input id to its value.
    """
    with _lock:
        counts = {
            conv_id: len(_pending[conv_id]) if conv_id in _pending else 0
            for conv_id in conversation_ids
        }
        revisions = {conv_id: _revisions.get(conv_id, 0) for conv_id in conversation_ids}
    return counts, revisions


def counts_for(conversation_ids: list[str]) -> dict[str, int]:
    """
    Batch lookup of pending counts for a list of session ids.

    Used by ``GET /v1/sessions`` to populate the
    ``pending_elicitations_count`` field on each
    :class:`omnigent.server.schemas.SessionListItem` in one
    pass without re-acquiring the lock per session.

    :param conversation_ids: Conversation/session ids to query,
        e.g. ``["conv_abc123", "conv_def456"]``.
    :returns: Mapping from each id in the input to its outstanding
        count. Ids not tracked in the index map to ``0``.
    """
    with _lock:
        return {
            conv_id: len(_pending[conv_id]) if conv_id in _pending else 0
            for conv_id in conversation_ids
        }


def pending_session_ids() -> list[str]:
    """
    Return ids of every session with at least one outstanding elicitation.

    Used by ``GET /v1/sessions/{id}`` to mirror descendant sub-agents'
    pending prompts into an ancestor snapshot: the snapshot walks up from
    these sessions to find the ones below it, so the lookup costs one
    batched read per tree level rather than a query per session in the
    snapshotted session's tree.

    :returns: Session ids with outstanding elicitations, e.g.
        ``["conv_child123"]``. Empty when nothing is pending anywhere.
    """
    with _lock:
        return list(_pending.keys())


def record_root(conversation_id: str, root_conversation_id: str) -> None:
    """
    Record the root conversation of a session with outstanding prompts.

    A no-op when the session has none, e.g. when its prompt resolved before
    the recording mirror ran, so nothing outlives the session's entry.

    :param conversation_id: Session with outstanding prompts, e.g.
        ``"conv_child123"``.
    :param root_conversation_id: The session's ``root_conversation_id``,
        e.g. ``"conv_root123"``.
    """
    with _lock:
        if conversation_id in _pending and _roots.get(conversation_id) != root_conversation_id:
            _set_root_locked(conversation_id, root_conversation_id)


def roots_for(conversation_ids: list[str]) -> dict[str, str]:
    """
    Return the recorded root conversations of the given sessions.

    :param conversation_ids: Session ids to look up, e.g.
        ``["conv_child123", "conv_other456"]``.
    :returns: Mapping from each id with a recorded root to that root. Ids
        without one are omitted.
    """
    with _lock:
        return {conv_id: _roots[conv_id] for conv_id in conversation_ids if conv_id in _roots}


def tree_session_page(
    root_conversation_id: str, *, start: str | None, inclusive: bool, limit: int
) -> tuple[list[str], bool]:
    """
    Return one page of the pending sessions recorded under a root, in id order.

    A session joins its root's list when the ancestor mirror records the root,
    so work is bounded by *limit*, not by the tree's or the replica's size.

    :param root_conversation_id: The tree's root, e.g. ``"conv_root123"``.
    :param start: Session id to resume from, or ``None`` for the first page.
    :param inclusive: Whether the page may begin with *start* itself.
    :param limit: Most session ids to return.
    :returns: The ids, and whether later ones were left out.
    """
    with _lock:
        members = _root_members.get(root_conversation_id)
        if members is None:
            return [], False
        return members.page(start, inclusive=inclusive, limit=limit)


def owned_prompt_page(
    conversation_id: str, *, after: str | None, limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """
    Return one page of a session's own prompts, in prompt id order.

    Copies mirrored in from descendants, and prompts whose id isn't
    :func:`feed_listable`, are never read. The events are the
    stored ones, not copies, so callers must never mutate them.

    :param conversation_id: Session to read, e.g. ``"conv_abc123"``.
    :param after: Prompt id to resume after, or ``None`` for the first page.
    :param limit: Most prompts to return.
    :returns: The request events, and whether later ones were left out.
    """
    with _lock:
        ids = _owned_ids.get(conversation_id)
        if ids is None:
            return [], False
        pending = _pending.get(conversation_id) or {}
        page, more = ids.page(after, inclusive=False, limit=limit)
        return [pending[eid] for eid in page if eid in pending], more


def snapshot_for(
    conversation_id: str, *, include_generation: bool = False
) -> list[dict[str, Any]]:
    """
    Return outstanding elicitation event payloads for one session.

    Used by ``GET /v1/sessions/{id}`` to replay outstanding
    ``response.elicitation_request`` events into the UI on cold
    load. Without replay, an elicitation emitted before the user
    opened the chat would never render — the SSE stream has no
    replay buffer.

    Returns deep copies of the stored event dicts so callers
    can mutate at any depth without poisoning the index. The
    elicitation event carries a nested ``params`` block; a
    shallow copy here would leak nested-dict mutations back into
    the index for subsequent reads.

    :param conversation_id: Conversation/session id to query,
        e.g. ``"conv_abc123"``.
    :returns: List of event dicts (each shaped like the original
        ``response.elicitation_request`` payload). Order is
        insertion order. Empty list when the session has no
        outstanding prompts.
    """
    with _lock:
        ids = _pending.get(conversation_id)
        if ids is None:
            return []
        result = []
        for elicitation_id, event in ids.items():
            copied = copy.deepcopy(event)
            if include_generation:
                # These are opening identifiers, not capabilities: answering still
                # requires the live router binding, grants, and generation check.
                params = event.get("params") or {}
                target = params.get("target_session_id") or conversation_id
                if elicitation_id in _pending.get(target, {}):
                    key = (target, elicitation_id)
                    if key not in _answer_generations:
                        _answer_generations[key] = secrets.token_hex(16)
                    copied["generation"] = _answer_generations[key]
            result.append(copied)
        return result


@contextmanager
def claim_answer(
    session_id: str,
    elicitation_id: str,
    generation: str | None = None,
    *,
    wait_timeout: float = 0,
):
    """Serialize UI and Factory answers; strict callers can only claim a known opening."""
    # A lost router receipt fences router retries only. A human can still answer;
    # the live claim serializes delivery and the runner retains its first verdict.
    key = (session_id, elicitation_id)
    owned_claim = None

    def acquire() -> _AnswerClaim | None:
        nonlocal owned_claim
        with _lock:
            previous = _answer_claims.get(key)
            if previous is None and (
                generation is None
                or (
                    _answer_generations.get(key) == generation
                    and _answer_attempts.get(key) != generation
                    and elicitation_id in _pending.get(session_id, {})
                )
            ):
                owned_claim = _AnswerClaim(router=generation is not None)
                _answer_claims[key] = owned_claim
            return previous

    previous = acquire()
    if owned_claim is None and wait_timeout > 0 and previous is not None and not previous.router:
        # Parent handoffs can win before a UI holder observes its conflict.
        previous.released.wait(wait_timeout)
        acquire()
    try:
        yield owned_claim is not None
    finally:
        if owned_claim is not None:
            with _lock:
                if _answer_claims.get(key) is owned_claim:
                    _answer_claims.pop(key)
            owned_claim.released.set()
            owned_claim.completion.set_result(None)


def answer_claim_release(session_id: str, elicitation_id: str) -> Future[None] | None:
    """Expose release without keeping a worker blocked while a human answer waits."""
    with _lock:
        claim = _answer_claims.get((session_id, elicitation_id))
        return claim.completion if claim is not None else None


def router_answer_in_flight(session_id: str, elicitation_id: str) -> bool:
    """Distinguish a competing strict router claim from an ordinary UI retry."""
    with _lock:
        claim = _answer_claims.get((session_id, elicitation_id))
        return claim is not None and claim.router


def begin_answer_attempt(session_id: str, elicitation_id: str, generation: str) -> bool:
    """Fence an ambiguous send until this opening leaves the pending index."""
    key = (session_id, elicitation_id)
    with _lock:
        if _answer_generations.get(key) != generation or _answer_attempts.get(key) == generation:
            return False
        _answer_attempts[key] = generation
        return True


def generation_is_current(session_id: str, elicitation_id: str, generation: str) -> bool:
    """Recheck an opening without creating a generation or a verdict."""
    with _lock:
        return _answer_generations.get(
            (session_id, elicitation_id)
        ) == generation and elicitation_id in _pending.get(session_id, {})


# Bounds on what one peeked prompt shows of a structured question or a preview.
_PEEK_QUESTIONS_MAX = 4
_PEEK_QUESTION_MAX_CHARS = 500
_PEEK_OPTIONS_MAX = 8
_PEEK_OPTION_MAX_CHARS = 120
_PEEK_PREVIEW_MAX_CHARS = 300


def project_for_peek(event: dict[str, Any]) -> dict[str, Any]:
    """
    Project a stored elicitation event into a compact peek item.

    ``sys_session_get_history`` returns a tail of compact conversation
    items so a parent agent can read a sub-agent's recent activity. A
    parked elicitation never lands in the conversation store (it lives
    only in this index — see the module docstring), so get_history must
    synthesize an item from the stored ``response.elicitation_request``
    payload. This projector produces that item, shaped to match the
    other compact items: a ``type`` discriminator plus the human-facing
    prompt and (form mode only) the fields being requested.

    Used by both read paths — the in-process
    :class:`omnigent.tools.builtins.spawn.SysSessionGetHistoryTool`
    (reads :func:`snapshot_for` directly) and the runner's REST
    get_history (reads the same payloads off the
    ``GET /v1/sessions/{id}`` snapshot). Both receive the identical
    event dict, so a single projector keeps the two outputs consistent.

    :param event: A stored ``response.elicitation_request`` event dict,
        as returned by :func:`snapshot_for`. Reads ``elicitation_id``
        and the nested ``params`` block (``message``, for form mode
        ``requestedSchema.properties``, ``ask_user_question`` and
        ``content_preview``).
    :returns: A compact dict, e.g.
        ``{"type": "pending_elicitation", "elicitation_id":
        "elicit_abc123", "prompt": "Approve running 'rm -rf'?",
        "fields": ["approve"]}``. ``prompt`` is ``None`` when the
        payload carried no message; ``fields`` is omitted when the
        elicitation is not a form (or has no declared properties).
        A structured question adds ``questions``, e.g. ``[{"question":
        "Which one?", "options": ["A", "B"]}]``; any other prompt with
        a preview of what it would allow adds ``preview``. Both are
        shortened.
    """
    params = event.get("params")
    params = params if isinstance(params, dict) else {}
    item: dict[str, Any] = {
        "type": "pending_elicitation",
        "elicitation_id": event.get("elicitation_id"),
        "prompt": params.get("message"),
    }
    schema = params.get("requestedSchema")
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict) and properties:
            item["fields"] = list(properties.keys())
    ask = params.get("ask_user_question")
    questions = ask.get("questions") if isinstance(ask, dict) else None
    preview = params.get("content_preview")
    if isinstance(questions, list):
        item["questions"] = [
            {
                "question": question["question"][:_PEEK_QUESTION_MAX_CHARS],
                "options": _peek_option_labels(question.get("options")),
            }
            for question in questions[:_PEEK_QUESTIONS_MAX]
            if isinstance(question, dict) and isinstance(question.get("question"), str)
        ]
    elif isinstance(preview, str) and preview:
        item["preview"] = preview[:_PEEK_PREVIEW_MAX_CHARS]
    return item


def _peek_option_labels(options: object) -> list[str]:
    """The labels of a structured question's options, shortened."""
    if not isinstance(options, list):
        return []
    labels = [option.get("label") for option in options if isinstance(option, dict)]
    texts = [label for label in labels if isinstance(label, str)]
    return [text[:_PEEK_OPTION_MAX_CHARS] for text in texts[:_PEEK_OPTIONS_MAX]]


def identity_for(conversation_id: str, elicitation_id: str) -> dict[str, Any] | None:
    """Retain an opening's identity without copying; callers must never mutate the event."""
    with _lock:
        return _pending.get(conversation_id, {}).get(elicitation_id)


def require_bounded_answer_event(event: dict[str, Any]) -> bool:
    """Bound the entire copy before a router reads it, including fields outside params."""
    refusal = OmnigentError(
        "Pending prompt exceeds the router validation budget; answer it in person",
        code=ErrorCode.FORBIDDEN,
    )
    nodes, text = 2048, 65536
    pending: list[tuple[Any, int]] = [(event, 0)]
    while pending:
        value, depth = pending.pop()
        nodes -= 1
        if nodes < 0 or depth > 16:
            raise refusal
        if isinstance(value, dict):
            if 2 * len(value) + len(pending) > nodes:
                raise refusal
            for key, child in value.items():
                if not isinstance(key, str):
                    raise refusal
                pending.extend(((key, depth + 1), (child, depth + 1)))
        elif isinstance(value, list):
            if len(value) + len(pending) > nodes:
                raise refusal
            pending.extend((child, depth + 1) for child in value)
        elif isinstance(value, str):
            text -= len(value)
            if text < 0:
                raise refusal
        elif isinstance(value, int):
            if value.bit_length() > 1024:
                raise refusal
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise refusal
        elif value is not None:
            raise refusal
    return True


@dataclass
class AnswerEventIdentity:
    """Bind a bounded snapshot to the exact index entry checked before its copy."""

    _event: dict[str, Any] | None = field(default=None, init=False, repr=False)

    def capture(self, event: dict[str, Any]) -> bool:
        require_bounded_answer_event(event)
        self._event = event
        return True

    def matches(self, current: dict[str, Any] | None) -> bool:
        return self._event is not None and current is self._event


def lookup(
    elicitation_id: str,
    *,
    conversation_id: str | None = None,
    condition: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """
    Look up a single outstanding elicitation by its correlation id.

    Returns the ``(conversation_id, event_payload)`` pair if the
    elicitation is still pending, or ``None`` if it has already been
    resolved, timed out, or was never tracked. Used by the standalone
    approval page route to render the elicitation prompt without
    requiring a database round-trip — the in-memory index already
    holds the full event payload.

    :param elicitation_id: The elicitation correlation id to look up,
        e.g. ``"elicit_abc123"``.
    :param conversation_id: Restrict lookup to this session. Callers that
        know the session must pass it: ancestor mirrors share the same id,
        so the first global match does not establish ownership.
    :param condition: Optional bounded check under the lock, before copying.
        It must not mutate or publish.
    :returns: ``(conversation_id, event_dict)`` when found, ``None``
        otherwise. The event dict is a deep copy so callers cannot
        mutate the index.
    """
    with _lock:
        if conversation_id is not None:
            event = _pending.get(conversation_id, {}).get(elicitation_id)
            if event is not None and condition is not None and not condition(event):
                return None
            return (conversation_id, copy.deepcopy(event)) if event is not None else None
        for conv_id, ids in _pending.items():
            if elicitation_id in ids and (condition is None or condition(ids[elicitation_id])):
                return conv_id, copy.deepcopy(ids[elicitation_id])
    return None


def native_resolution_for(
    conversation_id: str, elicitation_id: str
) -> Literal["unanswered", "confirmed"] | None:
    """Return recent resolution evidence; missing/evicted evidence is unknown."""
    with _lock:
        return _native_resolutions.get((conversation_id, elicitation_id))


def reset_for_tests() -> None:
    """
    Clear the entire index. For test isolation only.

    Tests that exercise the publish or dispatch paths can mutate
    the module-global state; this resets between tests so leak
    from one test doesn't change the behavior of another. Not for
    production callers — there is no legitimate use case for
    wiping the index at runtime.
    """
    global _observer
    with _lock:
        _pending.clear()
        _roots.clear()
        _root_members.clear()
        _owned_ids.clear()
        _native_resolutions.clear()
        _revisions.clear()
        _answer_generations.clear()
        _answer_claims.clear()
        _answer_attempts.clear()
    _observer = None
    set_prompt_change_hook(None)
    from omnigent.runner import pending_approvals

    pending_approvals.reset_for_tests()
