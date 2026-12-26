"""Best-effort persistence of per-session live state to the conversations table.

The sidebar's live fields — ``runner_online``, turn ``status``, the
pending-approval count, the background-shell flag, and the parked reason —
were historically served from in-memory caches
that exist only on the server replica holding a session's runner tunnel
(the tunnel registry, the SSE-relay status cache, and the
pending-elicitations index). Under host_id replica sharding a session
list / ``WS /v1/sessions/updates`` request can land on any replica, so
those fields must also live somewhere every replica can read: the
``conversations`` row (regional DB).

This module is the single write chokepoint. The in-memory caches remain
the synchronous source on the tunnel-holding replica; every cache write
also enqueues a row write here. Writes are:

- **best-effort** — failures are logged and dropped. A dropped write invalidates
  its dedupe entry, so the next identical publish can try again.
- **ordered** — a single-worker executor serializes writes, so a
  ``running`` → ``idle`` pair can never apply out of order.
- **off the event loop** — the store is synchronous SQLAlchemy; callers
  (the SSE relay, the tunnel handlers, the pub-sub hot path) only pay a
  dict check and a queue put. The write runs in a copy of the caller's
  ``contextvars`` (see :func:`_submit`) so the per-request
  ``workspace_scope`` — which every store query filters on — reaches the
  worker thread; a bare executor would run at the default workspace and
  every ``WHERE workspace_id == …`` would match no rows on a multi-tenant
  replica.
- **deduplicated** — re-publishing an unchanged status / count is a
  no-op, so chatty relays don't turn into row churn.

No-op until :func:`configure` wires a store (the server app does this at
startup); the runner process and unit tests that never configure it are
unaffected.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache

from omnigent.db.enum_codecs import SESSION_LIVE_STATUS
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.runtime import pending_elicitations
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    runner_seen_is_fresh,
)

if TYPE_CHECKING:
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.stores import ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

# The session's latest turn failure, as the status relay records it (see
# ``omnigent.server.routes._sessions.common``, too heavy to import here).
_LAST_TASK_ERROR_CODE_LABEL_KEY = "omnigent.last_task_error_code"
_LAST_TASK_ERROR_MESSAGE_LABEL_KEY = "omnigent.last_task_error_message"
# The only labels the post-start re-check reads.
_RUN_SETTLE_LABEL_KEYS = (
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    _LAST_TASK_ERROR_CODE_LABEL_KEY,
    _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
)

# Statuses the live-status codec can encode. Derived from the codec's own
# map so the two never drift. ``SessionStatusEvent.status`` additionally
# permits ``"launching"`` (runner-local sub-agent bookkeeping that never
# rides as an external ``session.status`` today), which the codec can't
# encode — see ``persist_live_status``.
_KNOWN_LIVE_STATUSES: frozenset[str] = frozenset(SESSION_LIVE_STATUS)

_store: ConversationStore | None = None
_host_session_recoverer: HostSessionRecoverer | None = None
# Scheduled-task store for the event-driven run-completion hook. Wired
# alongside ``_store`` by :func:`configure`; ``None`` disables the hook (the
# runner process and unit tests that never configure it are unaffected).
_scheduled_task_store: ScheduledTaskStore | None = None
# Single worker => writes apply in submission order (see module docstring).
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-live-state")
# Last status seen per session, for dedupe — the value whose write was
# enqueued, or (for an unencodable status) the value whose warning was
# already logged, so repeats of either are suppressed. Unbounded like the
# in-memory caches these writes mirror; entries live for the process.
_last_status: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


# Only the ordered writer accesses this workspace-scoped state. Eviction is
# acceptable: a straggler must be delayed between the index lock and enqueue
# while enough other sessions are written to evict its entry.
_pending_count_state: WorkspaceScopedCache[str, tuple[int, int | None]] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)
# Configuration can change without touching writer-owned ordering state.
_pending_count_configuration: tuple[ConversationStore | None, int] = (None, 0)
_pending_count_writer_epoch = -1
# Children read before lowering a stored pending count; a full page leaves it as is.
_PENDING_COUNT_REPAIR_CHILD_LIMIT = 128
# Sessions one repair may examine, counting the same-runner children it corrects.
_PENDING_COUNT_REPAIR_SESSION_BUDGET = 32
# Last parked reason persisted per session (``""`` = not parked), for dedupe.
_last_blocked_on: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# Handoffs to another replica per session. A write queued before a handoff sees
# the count change and is skipped, so it cannot overwrite the new owner's value.
_handoffs: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Only active children are indexed; run pages never enumerate a parent's history.
_active_child_parents: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
_active_child_counts: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
_child_activity_lock = threading.Lock()
# This process's own last touch_runner_liveness() stamp per runner id.
# Never erased by clear_runner_liveness — only configure() resets it.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by globally-unique runner_id
_last_liveness_stamp: dict[str, int] = {}


def configure(
    store: ConversationStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    *,
    host_session_recoverer: HostSessionRecoverer | None = None,
) -> None:
    """
    Wire (or clear) the stores live-state writes go to.

    :param store: The server's conversation store, or ``None`` to
        disable persistence (tests / non-server processes).
    :param scheduled_task_store: The server's scheduled-task store, enabling
        the event-driven run-completion hook
        (:func:`persist_scheduled_run_completion`); ``None`` disables it.
    :param host_session_recoverer: Configured recovery integration; ``None`` keeps
        recovery lifecycle writes disabled.
    """
    global _store, _scheduled_task_store, _host_session_recoverer, _pending_count_configuration
    _pending_count_configuration = (store, _pending_count_configuration[1] + 1)
    _store = store
    _host_session_recoverer = host_session_recoverer
    _scheduled_task_store = scheduled_task_store
    _last_status.clear()
    _last_blocked_on.clear()
    _handoffs.clear()
    _last_liveness_stamp.clear()
    with _child_activity_lock:
        _active_child_parents.clear()
        _active_child_counts.clear()


def records_recovery_turns(store: ConversationStore) -> bool:
    """
    Whether :func:`record_recovery_turn` can record anything into *store*.

    Reads only configuration, so a caller on the event loop can skip the worker hop.

    :param store: The store the caller would record into.
    :returns: ``True`` when a recovery integration is configured for *store*.
    """
    recoverer = _host_session_recoverer
    return recoverer is not None and recoverer.store is store and store.supports_session_recovery


def record_recovery_turn(
    store: ConversationStore,
    session_id: str,
    runner_id: str | None,
    response_id: str | None,
    *,
    finished: bool,
) -> None:
    """Persist lifecycle fences only for an explicitly configured recovery integration."""
    recoverer = _host_session_recoverer
    if recoverer is None or not records_recovery_turns(store) or not runner_id:
        return
    from omnigent.server.host_session_recovery import turn_evidence_host_id
    from omnigent.server.routes.sessions import _is_native_terminal_session

    conv = store.get_conversation(session_id)
    # Rows recovery ignores need no harness lookup; record_turn reuses this read.
    if conv is None or turn_evidence_host_id(conv, runner_id) is None:
        return
    # Native response frames acknowledge delivery; external status owns the turn.
    if _is_native_terminal_session(conv):
        return
    recoverer.record_turn(session_id, runner_id, response_id, finished=finished, conversation=conv)


def _remove_active_child(session_id: str) -> None:
    """Caller holds the activity lock."""
    parent_id = _active_child_parents.pop(session_id, None)
    if parent_id is not None:
        remaining = _active_child_counts[parent_id] - 1
        if remaining:
            _active_child_counts[parent_id] = remaining
        else:
            _active_child_counts.pop(parent_id, None)


def record_child_status(
    session_id: str, parent_id: str | None, status: str | None, *, handoffs: int
) -> None:
    """Maintain this replica's live-child rollup from ordered status events."""
    with _child_activity_lock:
        if handoff_count(session_id) != handoffs:
            return
        _remove_active_child(session_id)
        if parent_id is not None and status in ("running", "waiting"):
            _active_child_parents[session_id] = parent_id
            _active_child_counts[parent_id] = _active_child_counts.get(parent_id, 0) + 1


def has_active_child(parent_id: str) -> bool:
    """Whether this replica observes a running or waiting direct child."""
    with _child_activity_lock:
        return _active_child_counts.get(parent_id, 0) > 0


def conversation_store() -> ConversationStore | None:
    """
    Return the conversation store wired by :func:`configure`.

    :returns: The server's conversation store, or ``None`` when live-state
        persistence is disabled (tests / non-server processes).
    """
    return _store


def submit(
    description: str,
    fn: Callable[..., Any],
    *args: Any,
    on_failure: Callable[[], None] | None = None,
) -> Future[Any]:
    """
    Run one store-backed task on the ordered background worker.

    The task runs inside a snapshot of the *caller's* ``contextvars``
    (``copy_context().run``). The store filters every query on
    ``current_workspace_id()``, a ``ContextVar`` the multi-tenant request
    middleware binds per request via ``workspace_scope``; a bare
    ``ThreadPoolExecutor.submit`` would run the write at the default
    workspace (0), so on a multi-tenant replica every
    ``UPDATE ... WHERE workspace_id == …`` would match no rows and the
    whole cross-replica mirror would silently no-op. Copying the context
    is the same thing ``asyncio.to_thread`` (used on the read path) does.

    :param description: Log label on failure, e.g. ``"live_status"``.
    :param fn: The store method to call.
    :param args: Arguments for *fn*.
    :param on_failure: Optional zero-arg callback run (on the worker
        thread) when the write raises. Used to evict a dedupe entry so a
        dropped write's value can be re-attempted by the next identical
        publish instead of being swallowed.
    :returns: Future containing the result, or ``None`` after a logged write failure.
    """
    ctx = contextvars.copy_context()

    def _run() -> Any:
        try:
            return fn(*args)
        except Exception:  # best-effort display state
            with contextlib.suppress(Exception):
                _logger.warning(
                    "session live-state write failed (%s): session=%s status=%s",
                    description,
                    *(args if description == "live_status" else (None, None)),
                    exc_info=True,
                )
            if on_failure is not None:
                on_failure()
            return None

    return _executor.submit(ctx.run, _run)


def persist_live_status(session_id: str, status: str) -> None:
    """
    Persist a relay-observed turn status transition.

    Called wherever ``_session_status_cache`` is written. Deduplicated:
    only an actual transition reaches the database.

    :param session_id: Session/conversation identifier.
    :param status: One of ``idle`` / ``running`` / ``waiting`` / ``failed``.
    """
    if _store is None:
        return
    if status not in ("running", "waiting"):
        record_child_status(session_id, None, status, handoffs=handoff_count(session_id))
    if status not in _KNOWN_LIVE_STATUSES:
        # ``SessionStatusEvent.status`` permits values the live-status codec
        # can't encode (``"launching"``), and the relay forwards raw event
        # statuses. Drop unknown values here rather than at the store: the
        # encode would raise, and the best-effort ``_evict`` on that failure
        # would clear the dedupe entry, so every republish would re-attempt
        # and re-log. Warn once (this transition is deduped away) and skip.
        if _last_status.get(session_id) != status:
            _logger.warning(
                "session live-state: skipping unencodable status %r for %s",
                status,
                session_id,
            )
        _last_status[session_id] = status
        return
    if _last_status.get(session_id) == status:
        return
    _last_status[session_id] = status

    def _evict() -> None:
        # A dropped write must not leave the dedupe cache asserting this
        # value reached the DB — otherwise a later identical publish is
        # swallowed and the row stays stale until a *different* status
        # arrives. Evict only if we still own the entry (a newer publish
        # may have overwritten it, and its write is the live one).
        if _last_status.get(session_id) == status:
            _last_status.pop(session_id, None)

    submit("live_status", _store.set_session_live_status, session_id, status, on_failure=_evict)


def handoff_count(session_id: str) -> int:
    """
    Return how often this replica has handed *session_id* to another one.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :returns: The count, compared later to tell whether a handoff happened since.
    """
    return _handoffs.get(session_id, 0)


def _submit_while_owned(
    session_id: str,
    description: str,
    fn: Callable[..., object],
    *args: object,
    on_failure: Callable[[], None] | None = None,
    handoffs: int | None = None,
) -> Future[Any]:
    """
    Queue a write that is skipped if *session_id* is handed off before it runs.

    :param handoffs: :func:`handoff_count` when the write's request began; a
        handoff since then also skips it. ``None`` uses the count at queue time.
    :returns: Future of ``True`` once the write ran, or of ``None`` when it was
        skipped or failed.
    """
    if handoffs is None:
        handoffs = _handoffs.get(session_id, 0)

    def _write() -> bool | None:
        if _handoffs.get(session_id, 0) != handoffs:
            return None
        fn(*args)
        return True

    return submit(description, _write, on_failure=on_failure)


def forget_live_status(session_id: str) -> None:
    """Drop this process's dedupe state and queued writes for a session handed off."""
    with _child_activity_lock:
        _handoffs[session_id] = _handoffs.get(session_id, 0) + 1
        _remove_active_child(session_id)
    _last_status.pop(session_id, None)
    _last_blocked_on.pop(session_id, None)


def persist_scheduled_run_completion(
    conversation_id: str,
    run_status: str,
    *,
    turn_completed: bool = False,
    error_code: str | None = None,
    error: str | None = None,
) -> None:
    """Transition a scheduled-task run to terminal when its turn ends.

    The event-driven completion mechanism: called from ``_publish_status``
    wherever a session reaches a durable terminal edge (``idle`` = the turn
    completed, ``failed`` = it errored/disconnected). Most conversations are
    not scheduled-task fires, so the reverse lookup returns ``None`` and this
    is a cheap no-op; only a fired conversation with a still-``running`` run
    gets transitioned.

    Runs on the SAME ordered single-worker executor as
    :func:`persist_live_status`, inside a copy of the caller's ``contextvars``
    (see :func:`_submit`). This is load-bearing: the store filters every query
    on ``current_workspace_id()``, and the reverse lookup + ``update_run`` must
    resolve to the fired run's workspace — the relay call site's
    ``workspace_scope`` reaches the worker thread exactly as it does for the
    ``live_status`` mirror. A bare executor would run at workspace 0 and match
    no rows on a multi-tenant replica.

    A confirmed turn completion can precede transcript mirroring. Other idle
    edges require agent activity: Claude Code also reports idle while starting,
    before it has read the run's prompt.

    Idempotent by construction: ``update_run`` is conditional on
    ``WHERE status = running``, so a run already terminal (a fire-time
    ``skipped``/``failed``, or the startup/lazy backstop) is never clobbered
    and a terminal edge seen twice transitions at most once. Best-effort like
    the other writes here — a failure logs and is dropped; the backstop
    (startup sweep / lazy-on-read) is the durability guarantee for the rare
    dropped-write or restart-in-flight case.

    :param conversation_id: The fired conversation whose turn just ended.
    :param run_status: Terminal run status to set — ``"succeeded"`` (turn
        completed) or ``"failed"`` (turn errored/cancelled/disconnected).
    :param turn_completed: The harness confirmed the turn ended, even if its
        transcript has not reached the server yet.
    :param error_code: Short failure classification when ``run_status`` is
        ``"failed"`` (e.g. the conversation's ``last_task_error_code``).
    :param error: Optional human-readable failure detail for ``"failed"``.
    """
    store = _scheduled_task_store
    if store is None:
        return

    def _transition() -> None:
        _complete_running_run(
            store,
            conversation_id,
            run_status,
            turn_completed=turn_completed,
            error_code=error_code,
            error=error,
        )

    submit("scheduled_run_completion", _transition)


def settle_scheduled_run_if_turn_ended(conversation_id: str) -> Future[Any] | None:
    """Apply a completion that arrived before the fire recorded its run as ``running``.

    A fire records its run ``running`` only after the prompt is sent. A turn that
    ends sooner reaches :func:`persist_scheduled_run_completion` while the run is
    still ``starting``, where it matches no ``running`` run and is dropped. The fire
    calls this once its ``running`` write has committed: it reads the session's
    persisted live status and, if the turn has already ended, settles the run by
    the same rule the hook applies. An ``idle`` whose bound runner has gone stale
    is left alone: the orphan reconciler writes that ``idle`` while failing the
    run, and the row alone cannot tell it from a turn that succeeded.

    Either the hook sees the ``running`` run or this sees the terminal status.
    The hook's lookup runs after its ``live_status`` write (same ordered worker),
    so a lookup that missed the ``running`` run means that write had committed
    before the run was recorded, and this read sees it. Both settle through a
    conditional ``WHERE status = running`` update, so the run changes at most
    once. One conversation read when the turn is still going, the common case.

    :param conversation_id: The fired session, e.g. ``"conv_abc123"``.
    :returns: Future of the check on the ordered worker, or ``None`` when the
        completion hook is not wired.
    """
    store = _scheduled_task_store
    conversations = _store
    if store is None or conversations is None:
        return None

    def _settle() -> None:
        conversation = conversations.get_conversation(
            conversation_id, label_keys=_RUN_SETTLE_LABEL_KEYS
        )
        if conversation is None:
            return
        labels = conversation.labels or {}
        if conversation.live_status == "failed":
            # The relay clears these labels to "" rather than deleting them.
            _complete_running_run(
                store,
                conversation_id,
                "failed",
                error_code=labels.get(_LAST_TASK_ERROR_CODE_LABEL_KEY) or None,
                error=labels.get(_LAST_TASK_ERROR_MESSAGE_LABEL_KEY) or None,
            )
        elif (
            conversation.live_status == "idle"
            # A bound runner gone stale may mean the orphan reconciler wrote this
            # idle while failing the run; that is not a success, so leave the run
            # to the stale-run backstop rather than guess its outcome.
            and (
                conversation.runner_id is None
                or runner_seen_is_fresh(conversation.runner_last_seen)
            )
            and _labels_allow_run_activity(labels)
        ):
            _complete_running_run(store, conversation_id, "succeeded", conversation=conversation)

    return submit("scheduled_run_settle_after_start", _settle)


def _complete_running_run(
    store: ScheduledTaskStore,
    conversation_id: str,
    run_status: str,
    *,
    turn_completed: bool = False,
    error_code: str | None = None,
    error: str | None = None,
    conversation: Any = None,
) -> None:
    """Settle the session's ``running`` run, if it has one; see the completion hook.

    :param conversation: The session as already read, to skip re-reading it for
        the activity check; ``None`` reads it.
    """
    run = store.get_running_run_by_conversation(conversation_id)
    if run is None:
        # Not a scheduled fire, or its run is already terminal — nothing to
        # do. This is the common case (interactive sessions).
        return
    if (
        run_status == "succeeded"
        and not turn_completed
        and not _agent_worked_on_run(conversation_id, run.id, conversation)
    ):
        # The agent hasn't started on the run's prompt, so this idle isn't its end.
        return
    store.update_run(
        run.id,
        status=run_status,
        finished_at=int(time.time()),
        error=error,
        error_code=error_code,
    )


def _agent_worked_on_run(conversation_id: str, run_id: str, conversation: Any = None) -> bool:
    """Read durable activity evidence that bookkeeping cannot push out of a page."""
    if conversation is None:
        conversations = _store
        if conversations is None:
            return True
        conversation = conversations.get_conversation(conversation_id)
        if conversation is None:
            return False
    # Runs launched before run labels existed retain their idle-completion behavior.
    return (
        SCHEDULED_TASK_RUN_LABEL_KEY not in conversation.labels
        or conversation.labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) == run_id
    )


def _labels_allow_run_activity(labels: Mapping[str, str]) -> bool:
    """Whether the session's labels could show its current run's agent at work.

    Checked before the run lookup, so an idle session whose agent has not yet
    written for its run costs no second read.
    """
    run_id = labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
    return run_id is None or labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) == run_id


def persist_pending_count(conversation_id: str, count: int) -> None:
    """
    Persist an outstanding-elicitation count change.

    Wired as :func:`omnigent.runtime.pending_elicitations`'s persist
    hook; runs on the pub-sub hot path, so it must stay cheap.

    :param conversation_id: Session/conversation identifier.
    :param count: Outstanding elicitations, ``>= 0``.
    """
    store, epoch = _pending_count_configuration
    if store is None:
        return
    revision = pending_elicitations.count_notification_revision()
    submit("pending_count", _write_pending_count, store, conversation_id, revision, count, epoch)


def _prepare_pending_count_state(epoch: int) -> bool:
    """Reset writer-owned state when a newer store configuration reaches the writer."""
    global _pending_count_writer_epoch
    if epoch < _pending_count_writer_epoch:
        return False
    if epoch != _pending_count_writer_epoch:
        _pending_count_state.clear()
        _pending_count_writer_epoch = epoch
    return True


def _write_pending_count(
    store: ConversationStore, conversation_id: str, revision: int, count: int, epoch: int
) -> None:
    """Apply an ordered count submission on the live-state writer."""
    if not _prepare_pending_count_state(epoch):
        return
    last_revision, last_count = _pending_count_state.get(conversation_id, (0, None))
    # Revision 0 is an unsequenced direct call: apply it in queue order without
    # resetting the watermark established by index notifications.
    if revision and revision < last_revision:
        return
    watermark = max(revision, last_revision)
    if count == last_count:
        _pending_count_state[conversation_id] = (watermark, count)
        return
    # A failed write must fence older submissions but not dedupe a later publish.
    _pending_count_state[conversation_id] = (watermark, None)
    store.set_pending_elicitation_count(conversation_id, count)
    _pending_count_state[conversation_id] = (watermark, count)


# Longest an answer waits for its count write; past it the write lands after the answer.
_PENDING_COUNT_SETTLE_TIMEOUT_S = 2.0


async def settle_pending_count_writes() -> None:
    """
    Wait, bounded, until the pending-count writes queued so far are applied.

    The ordered writer runs submissions in order, so a no-op queued now runs
    after every count write queued before it. An answer that awaits this
    returns only once its drop is stored, so a list read from any replica
    no longer counts the answered prompt.
    """
    if _pending_count_configuration[0] is None:
        return
    # Straight onto the ordered worker, not through submit(): the marker writes
    # nothing, so it needs no request context and no store-side setup.
    settled = _executor.submit(lambda: None)
    try:
        await asyncio.wait_for(asyncio.wrap_future(settled), _PENDING_COUNT_SETTLE_TIMEOUT_S)
    except TimeoutError:
        _logger.warning(
            "pending count writes did not settle within %.1fs; answering first",
            _PENDING_COUNT_SETTLE_TIMEOUT_S,
        )


def reconcile_pending_count(
    conversation_id: str, stored_count: int | None, *, runner_id: str | None = None
) -> Future[Any] | None:
    """
    Repair a stored pending count that disagrees with this replica's index.

    Call only on the replica holding the session's runner, where the
    session's own prompts park. The repair runs on the ordered writer, so a
    count change made while it reads queues its own write behind the repair,
    and it writes nothing once the session is handed to another replica.
    Raising the stored count is always safe. Lowering it is safe only when no
    child counts a prompt: whichever replica records a child's prompt also
    mirrors it into this count, and that replica may be another one. A child
    on the same runner parks its prompts here too, so its own count is
    repaired first, within a bounded budget.

    :param conversation_id: Session/conversation identifier.
    :param stored_count: The session's stored count as the caller read it,
        or ``None`` when never reported.
    :param runner_id: The session's runner, which this replica holds.
        ``None`` takes every child's stored count as reported.
    :returns: Future of ``True`` once the repair ran, of ``None`` when it was
        skipped or failed; ``None`` without a store.
    """
    store, epoch = _pending_count_configuration
    if store is None:
        return None
    handoffs = _handoffs.get(conversation_id, 0)
    repair = _PendingCountRepair(store, runner_id, epoch)
    return _submit_while_owned(
        conversation_id,
        "pending_count_repair",
        repair.repair,
        conversation_id,
        stored_count or 0,
        lambda: _handoffs.get(conversation_id, 0) == handoffs,
        handoffs=handoffs,
    )


def _pending_count_snapshot(conversation_id: str) -> tuple[int, int]:
    counts, revisions = pending_elicitations.counts_and_revisions_for([conversation_id])
    return counts[conversation_id], revisions[conversation_id]


class _PendingCountRepair:
    """One repair of a session's stored pending count and its same-runner children."""

    def __init__(self, store: ConversationStore, runner_id: str | None, epoch: int) -> None:
        """
        :param store: Store holding the session and its children.
        :param runner_id: The runner this replica holds for the session, or ``None``.
        :param epoch: Store configuration generation.
        """
        self._store = store
        self._runner_id = runner_id
        self._epoch = epoch
        self._budget = _PENDING_COUNT_REPAIR_SESSION_BUDGET

    def repair(self, conversation_id: str, stored: int, owned: Callable[[], bool]) -> int:
        """
        Repair one stored count on the writer thread.

        :param conversation_id: Session whose stored count to repair.
        :param stored: Its stored count as last read.
        :param owned: Whether this replica still owns the session, checked
            before every write.
        :returns: The count the row holds after the repair.
        """
        if not _prepare_pending_count_state(self._epoch):
            return stored
        # The caller's stored value may differ from this replica's last write.
        # Fence older callbacks even when reconciliation does not write.
        live, revision = _pending_count_snapshot(conversation_id)
        last_revision, _ = _pending_count_state.get(conversation_id, (0, None))
        _pending_count_state[conversation_id] = (max(last_revision, revision), None)
        self._budget -= 1
        if live == stored or (
            live < stored
            and self._children_may_count_prompts(conversation_id, owned, correct=True)
        ):
            return stored
        # Read again: a prompt published during the child reads is counted now.
        count, revision = _pending_count_snapshot(conversation_id)
        if not self._write(conversation_id, count, revision, owned):
            return stored
        if count >= stored:
            return count
        # A child prompt published elsewhere after the check wrote the child's
        # count before its mirror into this row, so a second look finds it.
        try:
            restore = self._children_may_count_prompts(conversation_id, owned, correct=False)
        except Exception:
            _logger.warning(
                "pending-count repair could not confirm children; restoring the count",
                exc_info=True,
            )
            restore = True
        if not restore:
            return count
        live, revision = _pending_count_snapshot(conversation_id)
        restored = max(stored, live)
        return restored if self._write(conversation_id, restored, revision, owned) else count

    def _write(
        self, conversation_id: str, count: int, revision: int, owned: Callable[[], bool]
    ) -> bool:
        """Store *count* unless the session has been handed off; report whether it did."""
        if not owned():
            return False
        last_revision, _ = _pending_count_state.get(conversation_id, (0, None))
        watermark = max(last_revision, revision)
        _pending_count_state[conversation_id] = (watermark, None)
        self._store.set_pending_elicitation_count(conversation_id, count)
        _pending_count_state[conversation_id] = (watermark, count)
        return True

    def _child_owned(
        self, child_id: str, handoffs: int, parent_owned: Callable[[], bool]
    ) -> Callable[[], bool]:
        """
        Build the ownership check for a same-runner child being repaired.

        :param child_id: The child session.
        :param handoffs: The child's handoff count from before its activity was read.
        :param parent_owned: The ownership check of the session being repaired.
        :returns: A check that this replica still owns the child.
        """

        def owned() -> bool:
            if not parent_owned() or _handoffs.get(child_id, 0) != handoffs:
                return False
            # A rebind to another runner can land before this replica notices it.
            activity = self._store.get_session_activity([child_id]).get(child_id)
            return activity is not None and activity.runner_id == self._runner_id

        return owned

    def _children_may_count_prompts(
        self, conversation_id: str, owned: Callable[[], bool], *, correct: bool
    ) -> bool:
        """
        Report whether a child of the session may count an outstanding prompt.

        :param conversation_id: Parent session identifier.
        :param owned: The parent's ownership check, which every child write also passes.
        :param correct: Repair the stored counts of same-runner children first.
        :returns: ``True`` when a child's stored count or this replica's index
            counts a prompt, or when there are too many children to tell.
        """
        children = self._store.list_child_conversation_ids_page(
            conversation_id, limit=_PENDING_COUNT_REPAIR_CHILD_LIMIT
        )
        if len(children) >= _PENDING_COUNT_REPAIR_CHILD_LIMIT:
            return True
        child_ids = [child_id for child_id, _ in children]
        if any(pending_elicitations.counts_for(child_ids).values()):
            return True
        # Taken before the activity read, so a handoff during it fences the child.
        child_handoffs = {child_id: _handoffs.get(child_id, 0) for child_id in child_ids}
        for child_id, activity in self._store.get_session_activity(child_ids).items():
            child_stored = activity.pending_elicitation_count or 0
            if child_stored == 0:
                continue
            # A child on another runner may hold a genuine prompt elsewhere.
            if (
                not correct
                or self._runner_id is None
                or activity.runner_id != self._runner_id
                or self._budget <= 0
                or self.repair(
                    child_id,
                    child_stored,
                    self._child_owned(child_id, child_handoffs.get(child_id, 0), owned),
                )
                > 0
            ):
                return True
        return False


def persist_background_work_running(
    session_id: str,
    running: bool,
    *,
    runner_id: str | None = None,
    handoffs: int | None = None,
    reported_at: int | None = None,
) -> Future[Any] | None:
    """
    Persist whether a session's background shells outlive its ended turn.

    The stored row is what every replica's session list reads, so each report
    is written; the store keeps the newest by *reported_at*.

    :param session_id: Session/conversation identifier.
    :param running: ``True`` while a background shell outlives the turn.
    :param runner_id: The reporting runner, when known; the write applies only
        while the session is still bound to it.
    :param handoffs: :func:`handoff_count` when the report arrived; the write is
        skipped if the session was handed to another replica since.
    :param reported_at: When the runner decided *running*, in its epoch
        nanoseconds; an older report than the stored one is not written.
    :returns: Future of ``True`` once the write ran, of ``None`` when it was
        skipped or failed; ``None`` without a store.
    """
    if _store is None:
        return None
    return _submit_while_owned(
        session_id,
        "background_work_running",
        functools.partial(
            _store.set_background_work_running, runner_id=runner_id, reported_at=reported_at
        ),
        session_id,
        running,
        handoffs=handoffs,
    )


def clear_background_work_running(session_id: str, runner_id: str, *, unseen_since: int) -> None:
    """
    Clear a session's background flag while it is still bound to a departed runner.

    The write applies only while the session is bound to *runner_id* and that
    runner has not been seen since *unseen_since*, so neither a replacement
    runner's report nor one from the same runner reconnecting is erased.

    :param session_id: Session/conversation identifier.
    :param runner_id: The departed runner, e.g. ``"runner_abc123"``.
    :param unseen_since: Epoch seconds the runner must not have been seen since.
    """
    if _store is None:
        return
    _submit_while_owned(
        session_id,
        "background_work_running",
        functools.partial(
            _store.set_background_work_running, runner_id=runner_id, unseen_since=unseen_since
        ),
        session_id,
        False,
    )


def persist_blocked_on(session_id: str, blocked_on: str | None) -> None:
    """
    Persist why a running session's agent is parked on a terminal prompt.

    Called wherever ``_session_blocked_on_cache`` is written, which is every
    published status edge. Deduplicated: only a change reaches the database.

    :param session_id: Session/conversation identifier.
    :param blocked_on: The reason, e.g. ``"permission prompt"``, or ``None``
        when the session is not parked.
    """
    value = blocked_on or ""
    if _store is None or _last_blocked_on.get(session_id) == value:
        return
    _last_blocked_on[session_id] = value

    def _evict() -> None:
        # See persist_live_status._evict: a dropped write must not leave the
        # dedupe cache asserting this value reached the database.
        if _last_blocked_on.get(session_id) == value:
            _last_blocked_on.pop(session_id, None)

    _submit_while_owned(
        session_id,
        "blocked_on",
        _store.set_blocked_on,
        session_id,
        value or None,
        on_failure=_evict,
    )


def touch_runner_liveness(runner_ids: list[str]) -> None:
    """
    Stamp ``runner_last_seen`` (now) for sessions bound to live runners.

    Called on the tunnel-holding replica: once on runner-tunnel connect,
    then every ping interval from that tunnel's own ping loop
    (``runner_tunnel._ping_loop``). Re-stamping from the per-connection
    ping loop — rather than a central lifespan sweep over the whole
    registry — keeps the write inside the tunnel handler's
    ``workspace_scope``, so the row's ``workspace_id`` filter resolves to
    the owning workspace on a multi-tenant replica. It mirrors how the
    host tunnel refreshes ``host_store.heartbeat`` from its ping loop.

    Also records the stamp in :func:`last_liveness_stamp`, so a later
    disconnect on this same replica can tell its own writes apart from a
    fresher one another replica made after the runner re-tunnelled there.

    :param runner_ids: Runner ids with a live tunnel. Empty = no-op.
    """
    if _store is None or not runner_ids:
        return
    now = int(time.time())
    for runner_id in runner_ids:
        _last_liveness_stamp[runner_id] = now
    submit("runner_liveness", _store.touch_runner_liveness, list(runner_ids), now)


async def stamp_runner_liveness(runner_id: str) -> None:
    """
    Stamp ``runner_last_seen`` now and wait for the write to land.

    Called before a reconnecting runner's tunnel is registered. The background
    stamp can queue behind other writes, and in that gap another replica may
    settle the runner's running sessions as orphaned. A failed write is logged
    and the connection proceeds, as with the background stamp.

    :param runner_id: The reconnecting runner's id, e.g. ``"runner_abc123"``.
    """
    if _store is None:
        return
    now = int(time.time())
    _last_liveness_stamp[runner_id] = now
    try:
        await asyncio.to_thread(_store.touch_runner_liveness, [runner_id], now)
    except Exception:  # best-effort, like the background stamp
        _logger.warning("liveness stamp failed for %s", runner_id, exc_info=True)


def last_liveness_stamp(runner_id: str) -> int | None:
    """
    Return the last ``runner_last_seen`` value THIS process itself stamped.

    Lets a disconnect handler distinguish a stamp another replica wrote
    after the runner re-tunnelled there from one this replica wrote
    itself, without racing the best-effort write's own executor.

    :param runner_id: Runner id to look up.
    :returns: The epoch-second value from this process's most recent
        :func:`touch_runner_liveness` call naming *runner_id*, or
        ``None`` if it never stamped one.
    """
    return _last_liveness_stamp.get(runner_id)


def clear_runner_liveness(runner_id: str) -> None:
    """
    Clear ``runner_last_seen`` for a gracefully-disconnected runner.

    Flips the sidebar offline immediately instead of waiting out the
    freshness TTL. An ungraceful death (host / replica crash) never
    reaches this — the TTL self-corrects it. Passes this process's own
    last stamp as ``not_after``, so the clear can never erase a fresher
    stamp another replica already wrote for a runner that re-tunnelled
    there before this disconnect was processed.

    :param runner_id: The disconnected runner's id.
    """
    if _store is None:
        return
    submit(
        "runner_liveness_clear",
        _store.clear_runner_liveness,
        runner_id,
        last_liveness_stamp(runner_id),
    )
