"""Runner-local registry for asynchronous sub-agent dispatches.

Tracks each ``sys_session_send`` dispatch from launch to terminal status,
delivers terminal results to the parent session inbox, wakes the parent,
recovers undrained results after a runner restart, and records the
child→parent mapping used to mirror child status onto the parent stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
import math
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

import httpx
from fastapi.responses import JSONResponse

from omnigent._wrapper_labels import ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.debug_logging import runner_primary_session_id
from omnigent.entities.conversation import RUNTIME_MESSAGE_ORIGIN, message_label
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.bounded_queue import INBOX_CAP, bounded_put
from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.runner.policy_proxy import _ASK_GATE_DELIVERY_TIMEOUT
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.runner.native.interrupt import MarkSubagentTerminalAndWake

_logger = logging.getLogger("omnigent.runner.app")

_SUBAGENT_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


# Bound how long a sub-agent dispatch can wait for a start acknowledgment.
# A timeout reports uncertain launch status, not proof that the process is dead.
_SUBAGENT_LAUNCH_TIMEOUT_S_ENV = "OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S"
_DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S = 180.0
# Interval for the background sweep in the runner entrypoint.
SUBAGENT_LAUNCH_REAP_INTERVAL_S = 30.0


def resolve_subagent_launch_timeout_s() -> float:
    """
    Resolve the sub-agent launch liveness budget in seconds.

    Values ``<= 0`` disable the reaper. A non-numeric override is rejected
    with a warning and falls back to the default.

    :returns: The budget in seconds, e.g. ``180.0``.
    """
    raw = os.environ.get(_SUBAGENT_LAUNCH_TIMEOUT_S_ENV, "").strip()
    if not raw:
        return _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = None
    # Non-finite values (nan/inf) would silently disable reaping without the
    # explicit ``<= 0`` "disabled" intent — reject them like non-numeric input.
    if value is None or not math.isfinite(value):
        _logger.warning(
            "Invalid %s=%r; using default %ss",
            _SUBAGENT_LAUNCH_TIMEOUT_S_ENV,
            raw,
            _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S,
        )
        return _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S
    return value


_SUBAGENT_DELIVERY_DELIVERED = "delivered"
_SUBAGENT_DELIVERY_ALREADY_DELIVERED = "already_delivered"
_SUBAGENT_DELIVERY_UNTRACKED = "untracked"
_SUBAGENT_DELIVERY_MISSING_WORK_ENTRY = "missing_work_entry"
_SUBAGENT_DELIVERY_MISSING_PARENT_INBOX = "missing_parent_inbox"
# A delayed terminal op (an interrupt's grace-timer cancel) whose originating
# dispatch has since been replaced by a newer send on the reused child session.
# Dropped without touching the newer dispatch so an old timer never cancels it.
_SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH = "superseded_dispatch"
# Runner-owned labels on a child session that make sub-agent result delivery
# durable across a runner restart. The dispatch id is stamped when a turn is
# sent to the child; the delivered id is the receipt the parent's
# ``sys_read_inbox`` drain writes once it has consumed that turn's result.
SUBAGENT_DISPATCH_ID_LABEL_KEY = "omnigent.subagent.dispatch_id"
SUBAGENT_DELIVERED_ID_LABEL_KEY = "omnigent.subagent.delivered_id"


# Bounded retry budget for the sub-agent wake POST. The wake is the sole
# delivery signal for the last child of a fan-out, and Omnigent routinely
# returns a transient 503 RUNNER_UNAVAILABLE while the parent's runner tunnel
# is reconnecting, so a single attempt can strand the parent silently.
_WAKE_POST_MAX_ATTEMPTS = 3
_WAKE_POST_RETRY_BASE_DELAY_S = 0.5
_WAKE_POST_RETRY_MAX_DELAY_S = 4.0


# 4xx statuses that are transient and worth retrying (mirrors the forwarder's
# classification): everything else in 4xx is a permanent client-side rejection.
_WAKE_POST_TRANSIENT_4XX = frozenset({408, 409, 425, 429})

# A wake is an automated caller, so it waits out a 429 for up to two minutes (contract
# v1.1 gives automated callers 60-120 s): Retry-After as a floor, a jittered backoff,
# and the same stable_id on every send, so a short limit never strands the parent.
_WAKE_POST_RATE_LIMIT_BUDGET_S = 120.0


@dataclasses.dataclass
class _SubagentWorkEntry:
    """
    Runner-local state for one asynchronous ``sys_session_send`` dispatch.

    :param parent_session_id: Parent session id that invoked
        ``sys_session_send``, e.g. ``"conv_parent123"``.
    :param child_session_id: Child session id used as the work handle,
        e.g. ``"conv_child456"``.
    :param work_id: Unique id for this dispatch to the child session,
        e.g. ``"subagent_a1b2c3"``.
    :param agent: Sub-agent name from the parent spec, e.g.
        ``"researcher"``.
    :param title: Caller-provided child instance title, e.g. ``"auth"``.
    :param wrapper_label: Optional terminal wrapper label from the
        child session, e.g. ``"codex-native-ui"`` for codex-native
        native sub-agents.
    :param created_by: Human actor that dispatched this child turn, if
        known from the parent turn context.
    :param status: Current work status, e.g. ``"launching"`` or
        ``"running"``.
    :param output: Terminal child output or error text. ``None``
        while the work is still running.
    :param created_at: Unix timestamp when the dispatch was registered.
    :param completed_at: Unix timestamp when the dispatch reached a
        terminal status, or ``None`` while running.
    :param delivered: Whether the terminal payload has been pushed to
        the parent's inbox.
    :param cancellation_confirmed: Whether a native terminal edge confirmed
        an abort, rather than an interrupt merely being requested. An
        unconfirmed (optimistic grace-timer) cancellation can be corrected
        by a surviving child's later confirmed completion.
    :param corrected_status: The provisional status this terminal report
        overturned, e.g. ``"cancelled"`` when a confirmed completion
        corrected an optimistic cancellation. ``None`` for a direct report.
    :param launch_timed_out: Whether the recorded ``failed`` came from the
        launch-liveness reaper rather than from the child itself. Such a
        failure is a guess ("no start acknowledgment"), so a genuine
        terminal edge from the child afterwards must replace it.
    :param child_start_reported: Whether the child itself reported a
        running/waiting edge for this dispatch, or the dispatch joined a turn
        already in flight.
    :param child_start_response_id: Identity of a reported native start; ``None``
        preserves unidentified or restart-recovered start evidence.
    :param awaiting_child_start_since: Unix timestamp when runner delivery
        finalization first recorded a validated native receipt, or ``None``
        when no turn-start report is awaited.
    :param follow_up: Whether this turn was started directly in the child
        session after the parent's own dispatch had already returned, so its
        result reaches the parent as a follow-up rather than a dispatch reply.
    :param person_message: Whether a person's message in the child started
        this turn (a follow-up or a resumed dispatch) and no parent send has
        taken it over, so a refusal of that message can drop it.
    """

    parent_session_id: str
    child_session_id: str
    work_id: str
    agent: str
    title: str
    wrapper_label: str | None = None
    created_by: str | None = None
    status: str = "launching"
    output: str | None = None
    created_at: float = dataclasses.field(default_factory=time.time)
    completed_at: float | None = None
    delivered: bool = False
    cancellation_confirmed: bool = False
    corrected_status: str | None = None
    launch_timed_out: bool = False
    child_start_reported: bool = False
    child_start_response_id: str | None = None
    awaiting_child_start_since: float | None = None
    native_acceptance: NativeTurnAcceptance | None = None
    follow_up: bool = False
    person_message: bool = False


@dataclasses.dataclass(frozen=True)
class _SubagentDeliveryAck:
    """
    Result of attempting to deliver a terminal sub-agent payload.

    :param entry: Work entry whose delivery was attempted, or ``None``
        when the child session is not tracked in the work registry.
    :param delivered: Whether the payload is confirmed delivered to the
        parent inbox. True for both first delivery and already-delivered
        duplicate terminal reports.
    :param delivered_now: Whether this attempt pushed a new payload into
        the parent inbox.
    :param reason: Machine-readable outcome, e.g. ``"delivered"`` or
        ``"missing_parent_inbox"``.
    """

    entry: _SubagentWorkEntry | None
    delivered: bool
    delivered_now: bool
    reason: str


@dataclasses.dataclass(eq=False)
class _ChildAcceptanceRequest:
    """Identity evidence retained only while one delivery stream can still finalize."""

    child_session_id: str
    parent_session_id: str | None
    settled_response_ids: set[str] = dataclasses.field(default_factory=set)
    started_response_ids: set[str] = dataclasses.field(default_factory=set)
    unidentified_settlement: bool = False
    unidentified_settlement_work_ids: set[str | None] = dataclasses.field(default_factory=set)
    finished: bool = False


@dataclasses.dataclass
class _AcceptedChildTurn:
    acceptance: NativeTurnAcceptance
    accepted_at: float
    start_reported: bool = False


_subagent_work_by_child: dict[str, _SubagentWorkEntry] = {}
_subagent_work_by_parent: dict[str, set[str]] = {}
# Turn evidence survives dispatch draining or replacement until the matching settlement.
# Applying acceptance evidence does not consume the unresolved turn's original timestamp.
_children_reporting_start: dict[str, str | None] = {}
_children_accepted_turns: dict[str, _AcceptedChildTurn] = {}
# Pending request evidence survives settlement until delivery finalization or deletion.
_pending_child_acceptances: dict[str, set[_ChildAcceptanceRequest]] = {}
_drained_delivered_subagent_children: set[str] = set()
# Optimistic (grace-timer) cancellations, delivered then drained, kept so a
# surviving child's confirmed completion can still correct the parent under the
# same dispatch. Confirmed aborts are not kept; a new send or teardown clears it.
_provisional_cancelled_subagent_work: dict[str, _SubagentWorkEntry] = {}
# Parents whose restart-recovery scan completed in this process, plus a
# per-parent lock so an init racing a sys_read_inbox drain cannot run two
# scans that both pass the registry check and queue one result twice.
_subagent_recovery_done: set[str] = set()
_subagent_recovery_locks: dict[str, asyncio.Lock] = {}

# Per-(parent, agent_type) monotonic ordinal counter for structured
# sub-agent names (e.g. "researcher-1", "researcher-2").
_subagent_ordinal_counters: dict[tuple[str, str], int] = {}


def next_subagent_ordinal(parent_session_id: str, agent_type: str) -> int:
    """Return the next ordinal for a (parent, agent_type) pair and bump the counter."""
    key = (parent_session_id, agent_type)
    ordinal = _subagent_ordinal_counters.get(key, 0) + 1
    _subagent_ordinal_counters[key] = ordinal
    return ordinal


def recover_subagent_ordinals(
    parent_session_id: str,
    agent_type: str,
    existing_children: list[dict[str, object]],
) -> None:
    """Set the ordinal high-water mark from existing children after a runner restart."""
    import re

    key = (parent_session_id, agent_type)
    if key in _subagent_ordinal_counters:
        return
    pattern = re.compile(rf"^{re.escape(agent_type)}-(\d+)$")
    max_ordinal = 0
    for child in existing_children:
        session_name = child.get("session_name")
        if isinstance(session_name, str):
            m = pattern.match(session_name)
            if m:
                max_ordinal = max(max_ordinal, int(m.group(1)))
    _subagent_ordinal_counters[key] = max_ordinal


def new_subagent_work_id() -> str:
    """
    Mint the id of one sub-agent dispatch, e.g. ``"subagent_a1b2c3d4e5f6"``.

    :returns: A fresh dispatch id.
    """
    return f"subagent_{uuid.uuid4().hex[:12]}"


# Per-child locks serializing the classify+register step of an in-flight
# sub-agent send (see ``tool_dispatch._send_to_in_flight_child``), so two
# concurrent sends to one child can't install divergent work entries. Co-located
# with the work registries so it is torn down alongside them — otherwise a
# long-lived runner would accumulate one lock per steered child forever.
_in_flight_send_locks: dict[str, asyncio.Lock] = {}


def in_flight_send_lock(child_session_id: str) -> asyncio.Lock:
    """
    Return (creating on first use) the per-child in-flight-send lock.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The lock guarding that child's in-flight-send bookkeeping.
    """
    lock = _in_flight_send_locks.get(child_session_id)
    if lock is None:
        lock = asyncio.Lock()
        _in_flight_send_locks[child_session_id] = lock
    return lock


# Latest dispatch-id label write per child. Each write waits for the one before
# it, so a stalled older id never lands over a newer dispatch's id.
_dispatch_label_write_tails: dict[str, asyncio.Task[Any]] = {}


def ordered_dispatch_label_write[T](
    child_session_id: str, write: Callable[[], Awaitable[T]]
) -> asyncio.Task[T]:
    """
    Queue one dispatch-id label write for a child behind its earlier writes.

    Every writer of a child's dispatch-id label goes through here, so the label
    ends at the id of the most recently started dispatch. The order is taken
    when this is called, not when the write first runs.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param write: Performs the write once the child's earlier writes settle.
    :returns: The queued write; await it for its result, or leave it running.
    """
    previous = _dispatch_label_write_tails.get(child_session_id)

    async def _after_previous() -> T:
        if previous is not None:
            await asyncio.wait({previous})
        return await write()

    task = asyncio.get_running_loop().create_task(_after_previous())
    _dispatch_label_write_tails[child_session_id] = task

    def _forget(done: asyncio.Task[T]) -> None:
        if _dispatch_label_write_tails.get(child_session_id) is done:
            del _dispatch_label_write_tails[child_session_id]

    task.add_done_callback(_forget)
    return task


# Children a parent send is recording as its own dispatch (stamping its id, then
# registering it), counted per child; a follow-up does not start meanwhile.
_dispatches_being_recorded: dict[str, int] = {}


@contextlib.contextmanager
def recording_subagent_dispatch(child_session_id: str) -> Iterator[None]:
    """
    Mark a child as being claimed by a parent send until it is registered.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    """
    _dispatches_being_recorded[child_session_id] = (
        _dispatches_being_recorded.get(child_session_id, 0) + 1
    )
    try:
        yield
    finally:
        remaining = _dispatches_being_recorded.pop(child_session_id) - 1
        if remaining:
            _dispatches_being_recorded[child_session_id] = remaining


def register_subagent_work(
    *,
    parent_session_id: str,
    child_session_id: str,
    agent: str,
    title: str,
    wrapper_label: str | None = None,
    created_by: str | None = None,
    work_id: str | None = None,
) -> _SubagentWorkEntry:
    """
    Register one running sub-agent dispatch.

    Re-registering the same child replaces the prior entry so a
    repeated send to an existing child represents the latest turn.

    :param parent_session_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param child_session_id: Child session id, e.g.
        ``"conv_child456"``.
    :param agent: Sub-agent name, e.g. ``"researcher"``.
    :param title: Sub-agent instance title, e.g. ``"auth"``.
    :param wrapper_label: Optional child ``omnigent.wrapper``
        label, e.g. ``"claude-code-native-ui"``.
    :param created_by: Human actor that dispatched this child turn, if
        known from the parent turn context.
    :param work_id: Dispatch id already stamped on the child session,
        e.g. ``"subagent_a1b2c3d4e5f6"``; ``None`` mints a new one.
    :returns: The registered work entry.
    """
    prior = _subagent_work_by_child.get(child_session_id)
    if prior is not None:
        children = _subagent_work_by_parent.get(prior.parent_session_id)
        if children is not None:
            children.discard(child_session_id)
            if not children:
                _subagent_work_by_parent.pop(prior.parent_session_id, None)

    entry = _SubagentWorkEntry(
        parent_session_id=parent_session_id,
        child_session_id=child_session_id,
        work_id=work_id or new_subagent_work_id(),
        agent=agent,
        title=title,
        wrapper_label=wrapper_label,
        created_by=created_by,
    )
    _drained_delivered_subagent_children.discard(child_session_id)
    _provisional_cancelled_subagent_work.pop(child_session_id, None)
    _subagent_work_by_child[child_session_id] = entry
    _subagent_work_by_parent.setdefault(parent_session_id, set()).add(child_session_id)
    return entry


def get_subagent_work(child_session_id: str) -> _SubagentWorkEntry | None:
    """
    Return registered sub-agent work by child session id.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The work entry, or ``None`` if the child is not tracked.
    """
    return _subagent_work_by_child.get(child_session_id)


def mark_subagent_work_started(child_session_id: str) -> _SubagentWorkEntry | None:
    """
    Promote a sub-agent dispatch from launch bookkeeping to real execution.

    ``sys_session_send`` creates the child session and registers work before
    the child harness has proven it started. The first child
    ``session.status:running`` / ``waiting`` edge is that proof.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The updated work entry, or ``None`` if the child is untracked.
    """
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        return None
    if entry.status in {"launching", "waiting"}:
        entry.status = "running"
    return entry


def begin_subagent_child_acceptance(child_session_id: str) -> _ChildAcceptanceRequest:
    """Retain native status identities until this delivery stream's finalizer exits."""
    entry = get_subagent_work(child_session_id)
    meta = _child_session_parents.get(child_session_id)
    request = _ChildAcceptanceRequest(
        child_session_id=child_session_id,
        parent_session_id=entry.parent_session_id
        if entry is not None
        else meta.parent_id
        if meta
        else None,
    )
    _pending_child_acceptances.setdefault(child_session_id, set()).add(request)
    return request


def finish_subagent_child_acceptance(request: _ChildAcceptanceRequest) -> None:
    """Release a delivery request and every settled identity retained for it."""
    requests = _pending_child_acceptances.get(request.child_session_id)
    if requests is not None:
        requests.discard(request)
        if not requests:
            _pending_child_acceptances.pop(request.child_session_id, None)
    request.finished = True
    request.settled_response_ids.clear()
    request.started_response_ids.clear()
    request.unidentified_settlement = False
    request.unidentified_settlement_work_ids.clear()


def note_subagent_child_start_reported(
    child_session_id: str, *, response_id: str | None = None
) -> None:
    """Record real native start evidence, retaining its existing response identity."""
    if not response_id or not response_id.startswith("codex_") or response_id == "codex_":
        response_id = None
    _children_reporting_start[child_session_id] = response_id
    for request in _pending_child_acceptances.get(child_session_id, ()):
        if response_id is not None:
            request.started_response_ids.add(response_id)
    accepted = _children_accepted_turns.get(child_session_id)
    if accepted is not None and (
        response_id is None or accepted.acceptance.response_id == response_id
    ):
        accepted.start_reported = True
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is not None and (
        response_id is None
        or entry.native_acceptance is None
        or entry.native_acceptance.response_id == response_id
    ):
        if entry.child_start_reported and entry.child_start_response_id != response_id:
            entry.child_start_response_id = None
        else:
            entry.child_start_response_id = response_id
        entry.child_start_reported = True
        entry.awaiting_child_start_since = None


def note_subagent_child_turn_settled(
    child_session_id: str, *, response_id: str | None = None
) -> None:
    """Settle only matching evidence; stale receipts live no longer than pending requests."""
    if not response_id or not response_id.startswith("codex_") or response_id == "codex_":
        response_id = None
    entry = _subagent_work_by_child.get(child_session_id)
    for request in _pending_child_acceptances.get(child_session_id, ()):
        if response_id is None:
            request.unidentified_settlement = True
            request.unidentified_settlement_work_ids.add(entry.work_id if entry else None)
        else:
            request.settled_response_ids.add(response_id)
            request.started_response_ids.discard(response_id)
    if response_id is None or _children_reporting_start.get(child_session_id) == response_id:
        _children_reporting_start.pop(child_session_id, None)
    accepted = _children_accepted_turns.get(child_session_id)
    if response_id is None or (
        accepted is not None and accepted.acceptance.response_id == response_id
    ):
        _children_accepted_turns.pop(child_session_id, None)
    if (
        entry is not None
        and response_id is not None
        and entry.child_start_response_id == response_id
    ):
        entry.child_start_reported = False
        entry.child_start_response_id = None
    if entry is not None and (
        response_id is None
        or (
            entry.native_acceptance is not None
            and entry.native_acceptance.response_id == response_id
        )
    ):
        entry.awaiting_child_start_since = None
        entry.native_acceptance = None


def apply_child_start_evidence(entry: _SubagentWorkEntry) -> None:
    """Apply retained acceptance/start evidence to one newly registered dispatch."""
    child_id = entry.child_session_id
    accepted = _children_accepted_turns.get(child_id)
    reported = child_id in _children_reporting_start and (
        accepted is None
        or _children_reporting_start[child_id] is None
        or _children_reporting_start[child_id] == accepted.acceptance.response_id
    )
    if accepted is not None:
        entry.native_acceptance = accepted.acceptance
        entry.child_start_reported = accepted.start_reported or reported
        if entry.child_start_reported:
            entry.child_start_response_id = (
                _children_reporting_start[child_id] if reported else None
            )
        entry.awaiting_child_start_since = (
            None if entry.child_start_reported else accepted.accepted_at
        )
    elif reported:
        entry.child_start_reported = True
        entry.child_start_response_id = _children_reporting_start[child_id]
        entry.awaiting_child_start_since = None


@dataclasses.dataclass(frozen=True)
class SubagentFollowUpTarget:
    """
    Where a turn started directly in a sub-agent session reports its result.

    :param parent_session_id: Parent session id, e.g. ``"conv_parent123"``.
    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param agent: Sub-agent name, e.g. ``"researcher"``.
    :param title: Sub-agent instance title, e.g. ``"auth"``.
    :param wrapper_label: Optional child ``omnigent.wrapper`` label.
    :param created_by: Person who sent the message, if known.
    :param resumed_dispatch_id: An outstanding dispatch id this turn continues
        (the runner lost it, e.g. across a restart), or ``None`` for a new
        follow-up. Ignored once the runner has delivered a result for the child.
    :param native: Whether the child runs a native harness.
    """

    parent_session_id: str
    child_session_id: str
    agent: str
    title: str
    wrapper_label: str | None = None
    created_by: str | None = None
    resumed_dispatch_id: str | None = None
    native: bool = False


def subagent_follow_up_can_start(child_session_id: str, *, native: bool = False) -> bool:
    """
    Whether a turn starting in a child now belongs to no parent dispatch.

    A parent dispatch registers its work before posting to the child, so a live
    entry, or a send still recording one, means the turn is that dispatch's. A
    result still awaiting delivery, a launch-timeout guess the child's own edge
    must replace, or a native optimistic cancellation a surviving turn may still
    correct, is kept.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param native: Whether the child runs a native harness.
    :returns: ``True`` when the child has no dispatch that would carry the turn.
    """
    if child_session_id in _dispatches_being_recorded:
        return False
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        return not (native and child_session_id in _provisional_cancelled_subagent_work)
    if native and entry.status == "cancelled" and not entry.cancellation_confirmed:
        return False
    return (
        entry.status in _SUBAGENT_TERMINAL_STATUSES
        and entry.delivered
        and not entry.launch_timed_out
    )


def start_subagent_follow_up(target: SubagentFollowUpTarget) -> _SubagentWorkEntry | None:
    """
    Track an accepted turn started directly in a child whose dispatch returned.

    The entry is delivered to the parent inbox through the same terminal path as
    a dispatch, once. A new follow-up is marked so the parent reads it as one;
    a resumed outstanding dispatch keeps its id and reads as that dispatch.

    :param target: The resolved parent and identity for the child's turn.
    :returns: The registered entry, or ``None`` when a dispatch now carries the
        turn or the session is its own parent.
    """
    child_id = target.child_session_id
    if target.parent_session_id == child_id:
        return None
    if not subagent_follow_up_can_start(child_id, native=target.native):
        return None
    resumed_dispatch_id = target.resumed_dispatch_id
    # Recovery may have delivered that dispatch since intake; this turn is then new.
    if resumed_dispatch_id is not None and (
        child_id in _subagent_work_by_child or child_id in _drained_delivered_subagent_children
    ):
        resumed_dispatch_id = None
    entry = register_subagent_work(
        parent_session_id=target.parent_session_id,
        child_session_id=child_id,
        agent=target.agent,
        title=target.title,
        wrapper_label=target.wrapper_label,
        created_by=target.created_by,
        work_id=resumed_dispatch_id,
    )
    # The turn starts with this message, so the launch reaper has nothing to bound.
    entry.status = "running"
    entry.follow_up = resumed_dispatch_id is None
    entry.person_message = True
    apply_child_start_evidence(entry)
    meta = _child_session_parents.get(child_id)
    if meta is None or meta.parent_id != target.parent_session_id:
        register_child_session(
            child_id,
            parent_session_id=target.parent_session_id,
            title=f"{target.agent}:{target.title}",
            tool=target.agent,
            session_name=target.title,
        )
    return entry


def discard_refused_person_turn(child_session_id: str) -> _SubagentWorkEntry | None:
    """
    Drop a turn a person's message started when the harness never received it.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The dropped entry, or ``None`` when the child's turn is not one.
    """
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None or not entry.person_message or entry.status in _SUBAGENT_TERMINAL_STATUSES:
        return None
    unregister_subagent_work(child_session_id, work_id=entry.work_id)
    return entry


def is_framework_message(body: Mapping[str, object]) -> bool:
    """
    Whether a message was posted by Omnigent or another agent rather than a person.

    Wake notices, timer firings and other framework notices are marked meta or
    open with ``[System:``. A generated prompt, such as another session's
    message or a ``/loop`` run, carries an ``origin``; an older server sends a
    session's message without one, in its ``[Message from session`` envelope.
    A person's answer to the child's question, which the runner relays as a
    notice the server stamps with the runtime origin, is not one.

    :param body: Runner message body, e.g. ``{"content": [...], "is_meta": True}``.
    :returns: ``True`` for a message no person sent.
    """
    if body.get("is_meta") is True:
        return True
    origin = message_label(body.get("origin"))
    content = body.get("content")
    if isinstance(content, list):
        content = next(
            (
                block.get("text")
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ),
            None,
        )
    text = content if isinstance(content, str) else ""
    # A person's late answer to the child's own question is relayed as a notice.
    if text.startswith(_PERSON_ANSWER_NOTICE_PREFIXES) and origin in (
        None,
        RUNTIME_MESSAGE_ORIGIN,
    ):
        return False
    if origin is not None:
        return True
    return text.startswith(("[System:", _PEER_MESSAGE_ENVELOPE_PREFIX))


# Matches omnigent.server.session_orchestration.orchestration_message's envelope.
_PEER_MESSAGE_ENVELOPE_PREFIX = "[Message from session "

_PERSON_ANSWER_NOTICE_PREFIXES = (
    "[System: the user answered your question",
    "[System: the user dismissed your question",
)


def arm_subagent_child_start_timeout(
    child_session_id: str,
    *,
    acceptance: NativeTurnAcceptance | None = None,
    request: _ChildAcceptanceRequest | None = None,
    now: float | None = None,
) -> None:
    """Bound an authoritative accepted native turn, never a settled or unidentified receipt.

    The clock starts when runner delivery finalization records a validated receipt.
    Repeated receipts for the same unresolved turn retain its first recorded time.
    Missing identity cannot arm a deadline or erase unresolved evidence. The generic
    response ID remains the request-ownership guard, independently of native identity.
    """
    if (
        request is None
        or request.finished
        or request not in _pending_child_acceptances.get(child_session_id, ())
    ):
        return
    entry = _subagent_work_by_child.get(child_session_id)
    # An unidentified edge settles the tracked work, not an identified replacement.
    # Without a tracked work boundary, retain the conservative exemption.
    if request.unidentified_settlement and (
        entry is None
        or None in request.unidentified_settlement_work_ids
        or entry.work_id in request.unidentified_settlement_work_ids
    ):
        _children_accepted_turns.pop(child_session_id, None)
        if entry is not None:
            entry.awaiting_child_start_since = None
            entry.native_acceptance = None
        return
    if (
        acceptance is None
        or acceptance.session_id != child_session_id
        or not acceptance.thread_id
        or not acceptance.response_id.startswith("codex_")
        or acceptance.response_id == "codex_"
    ):
        return
    if acceptance.response_id in request.settled_response_ids:
        return
    reported = acceptance.response_id in request.started_response_ids or (
        child_session_id in _children_reporting_start
        and _children_reporting_start[child_session_id] in (None, acceptance.response_id)
    )
    stamp = time.time() if now is None else now
    accepted = _children_accepted_turns.get(child_session_id)
    if accepted is not None and accepted.acceptance == acceptance:
        accepted.start_reported |= reported
    else:
        accepted = _AcceptedChildTurn(acceptance, stamp, reported)
        _children_accepted_turns[child_session_id] = accepted
    if entry is None or entry.status != "running":
        return
    if entry.child_start_reported:
        if entry.child_start_response_id in (None, acceptance.response_id):
            accepted.start_reported = True
            return
        entry.child_start_reported = False
        entry.child_start_response_id = None
    if accepted.start_reported:
        entry.child_start_reported = True
        entry.child_start_response_id = (
            acceptance.response_id
            if _children_reporting_start.get(child_session_id) == acceptance.response_id
            else None
        )
        entry.awaiting_child_start_since = None
    else:
        entry.awaiting_child_start_since = accepted.accepted_at
    entry.native_acceptance = acceptance


def unregister_subagent_work(
    child_session_id: str,
    *,
    work_id: str | None = None,
    remember_drained_delivery: bool = False,
) -> None:
    """
    Remove sub-agent work tracking for a child session.

    Used when the child-message POST fails before a handle has been
    returned to the LLM.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param work_id: Optional dispatch id guard. When provided, the
        current registry entry is removed only if it still belongs to
        that dispatch.
    :param remember_drained_delivery: Whether to remember a delivered
        entry as drained so duplicate terminal status reports for the
        same child are acknowledged as already delivered.
    :returns: None.
    """
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        return
    if work_id is not None and entry.work_id != work_id:
        return
    if remember_drained_delivery and entry.delivered:
        _drained_delivered_subagent_children.add(child_session_id)
        if entry.status == "cancelled" and not entry.cancellation_confirmed:
            # Keep an optimistic cancellation so a surviving child's confirmed
            # completion can still correct this drained record.
            _provisional_cancelled_subagent_work[child_session_id] = entry
        else:
            _provisional_cancelled_subagent_work.pop(child_session_id, None)
    _subagent_work_by_child.pop(child_session_id, None)
    _in_flight_send_locks.pop(child_session_id, None)
    children = _subagent_work_by_parent.get(entry.parent_session_id)
    if children is None:
        return
    children.discard(child_session_id)
    if not children:
        _subagent_work_by_parent.pop(entry.parent_session_id, None)


def unregister_subagent_work_for_session(session_id: str) -> None:
    """
    Remove sub-agent work associated with a deleted session.

    A deleted session can be either the child work handle itself or
    the parent that owns several child handles. Both indexes are
    cleaned so runner-local state cannot outlive the session tree.

    :param session_id: Session id being deleted, e.g.
        ``"conv_parent123"`` or ``"conv_child456"``.
    :returns: None.
    """
    unregister_subagent_work(session_id)
    children_to_forget = {session_id} | _subagent_work_by_parent.get(session_id, set())
    children_to_forget.update(
        child_id
        for child_id, meta in _child_session_parents.items()
        if meta.parent_id == session_id
    )
    children_to_forget.update(
        child_id
        for child_id, requests in _pending_child_acceptances.items()
        if any(request.parent_session_id == session_id for request in requests)
    )
    for child_id in children_to_forget:
        for request in list(_pending_child_acceptances.get(child_id, ())):
            finish_subagent_child_acceptance(request)
        note_subagent_child_turn_settled(child_id)
    _drained_delivered_subagent_children.discard(session_id)
    _provisional_cancelled_subagent_work.pop(session_id, None)
    _in_flight_send_locks.pop(session_id, None)
    for child_id in list(_subagent_work_by_parent.get(session_id, set())):
        _subagent_work_by_child.pop(child_id, None)
        _drained_delivered_subagent_children.discard(child_id)
        _provisional_cancelled_subagent_work.pop(child_id, None)
        _in_flight_send_locks.pop(child_id, None)
    # Drained optimistic cancellations are retained keyed by child id, outside the
    # parent-child index, so clear this parent's retained records too: a late
    # completion then acknowledges as delivered instead of re-registering work.
    for child_id, provisional in list(_provisional_cancelled_subagent_work.items()):
        if provisional.parent_session_id == session_id:
            _provisional_cancelled_subagent_work.pop(child_id, None)
    _subagent_work_by_parent.pop(session_id, None)


def list_subagent_work(parent_session_id: str) -> list[_SubagentWorkEntry]:
    """
    List sub-agent work registered by a parent session.

    :param parent_session_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Work entries ordered by creation time.
    """
    child_ids = _subagent_work_by_parent.get(parent_session_id, set())
    entries = [
        entry
        for child_id in child_ids
        if (entry := _subagent_work_by_child.get(child_id)) is not None
    ]
    return sorted(entries, key=lambda entry: entry.created_at)


# Harness whose sub-agents live as threads inside the parent's own app-server.
_CODEX_NATIVE_HARNESS = "codex-native"


def is_codex_native_subagent_wrapper(wrapper_label: str | None) -> bool:
    """
    Whether a child's wrapper label marks it a codex-native sub-agent.

    Covers both a codex-spawned sub-agent and a ``/side`` side chat: each is a
    thread inside the parent's own app-server, so codex consumes its result in
    the thread tree and the parent is never waiting on the Omnigent inbox for it.

    :param wrapper_label: The child's ``omnigent.wrapper`` label, or ``None``.
    :returns: ``True`` when the child is a codex-native sub-agent.
    """
    if wrapper_label is None:
        return False
    agent = native_coding_agent_for_harness(_CODEX_NATIVE_HARNESS)
    return agent is not None and wrapper_label == agent.subagent_wrapper_label


def subagent_needs_inbox_wake(entry: _SubagentWorkEntry) -> bool:
    """
    Decide whether the runner should wake the parent for an inbox result.

    :param entry: Child dispatch whose terminal result is in the parent inbox.
    :returns: Whether the parent needs a separate Omnigent wake.
    """
    if entry.wrapper_label == ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE:
        # agy resumes its own parent when a native child cascade completes.
        return entry.status != "completed"
    return not is_codex_native_subagent_wrapper(entry.wrapper_label)


def latest_wake_eligible_subagent_work(
    entries: list[_SubagentWorkEntry],
) -> _SubagentWorkEntry | None:
    """
    The most recently completed entry that still owes the parent an inbox wake.

    Stranded-wake recovery nudges an idle parent to drain its inbox, so it must
    skip results handled by the native parent. A later native completion
    must not shadow an independent child whose inbox wake is still owed.

    :param entries: Candidate work entries for one parent.
    :returns: The latest wake-eligible entry, or ``None`` when none needs a wake.
    """
    eligible = [entry for entry in entries if subagent_needs_inbox_wake(entry)]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda entry: entry.completed_at if entry.completed_at is not None else 0.0,
    )


def wrapper_label_from_labels(labels: object) -> str | None:
    """
    Return a child's ``omnigent.wrapper`` label from its session labels.

    :param labels: Session labels as the server returns them, e.g.
        ``{"omnigent.wrapper": "codex-native-ui"}``.
    :returns: The wrapper label, or ``None`` when absent or not a string.
    """
    if not isinstance(labels, Mapping):
        return None
    wrapper = labels.get(WRAPPER_LABEL_KEY)
    return wrapper if isinstance(wrapper, str) and wrapper else None


def undelivered_subagent_dispatch_id(labels: Mapping[str, object]) -> str | None:
    """
    Return the dispatch id of a child turn whose result the parent never drained.

    :param labels: Child session labels, e.g.
        ``{"omnigent.subagent.dispatch_id": "subagent_a1b2c3d4e5f6"}``.
    :returns: The dispatch id when the delivered-id receipt is missing or
        names an earlier turn; ``None`` for a drained turn, or for a child
        created before dispatch ids were stamped.
    """
    dispatch_id = labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY)
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return None
    if labels.get(SUBAGENT_DELIVERED_ID_LABEL_KEY) == dispatch_id:
        return None
    return dispatch_id


class _SubagentRecoveryReadError(Exception):
    """A sessions API read needed by restart recovery returned a non-200."""


async def _get_recovery_page(
    server_client: httpx.AsyncClient, path: str, params: dict[str, str]
) -> Any:
    """
    Read one page of a sessions API listing for restart recovery.

    :param server_client: HTTP client connected to the Omnigent server.
    :param path: Sessions API path, e.g. ``"/v1/sessions/conv_p/child_sessions"``.
    :param params: Query parameters, e.g. ``{"limit": "1000"}``.
    :returns: The decoded JSON page.
    :raises _SubagentRecoveryReadError: When the server returns a non-200.
    """
    response = await server_client.get(path, params=params, timeout=10.0)
    if response.status_code != 200:
        raise _SubagentRecoveryReadError(f"{path} returned {response.status_code}")
    return response.json()


async def _list_child_sessions(
    server_client: httpx.AsyncClient, parent_id: str
) -> list[_JsonObject]:
    """
    Return every child-session summary of a parent, following pagination.

    :param server_client: HTTP client connected to the Omnigent server.
    :param parent_id: Parent session id, e.g. ``"conv_parent123"``.
    :returns: Child summaries as returned by the sessions API.
    :raises _SubagentRecoveryReadError: When a page read fails.
    """
    children: list[_JsonObject] = []
    params: dict[str, str] = {"limit": "1000"}
    while True:
        page = await _get_recovery_page(
            server_client, f"/v1/sessions/{parent_id}/child_sessions", params
        )
        children.extend(page.get("data", []))
        if not page.get("has_more") or not page.get("last_id"):
            return children
        params["after"] = page["last_id"]


async def _fetch_latest_assistant_text(
    server_client: httpx.AsyncClient, session_id: str
) -> str | None:
    """
    Return the newest assistant message text of a session, reading newest first.

    :param server_client: HTTP client connected to the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_child456"``.
    :returns: Joined text blocks of the newest assistant message (empty when
        that message carries no text, matching live delivery), or ``None``
        when the transcript holds no assistant message.
    :raises _SubagentRecoveryReadError: When a page read fails.
    """
    params: dict[str, str] = {"limit": "100", "order": "desc"}
    while True:
        page = await _get_recovery_page(server_client, f"/v1/sessions/{session_id}/items", params)
        for item in page.get("data", []):
            if item.get("type") != "message" or item.get("role") != "assistant":
                continue
            return "\n".join(
                block["text"]
                for block in item.get("content", [])
                if block.get("type") in {"output_text", "text"} and block.get("text")
            )
        if not page.get("has_more") or not page.get("last_id"):
            return None
        params["after"] = page["last_id"]


async def _recover_subagent_results_from_server(
    *,
    server_client: httpx.AsyncClient,
    parent_id: str,
    schedule_wake: Callable[[_SubagentWorkEntry], None],
) -> None:
    """
    Re-queue terminal child results whose delivery receipt is missing.

    A child turn is stamped with a dispatch id when it is sent, and the
    parent's ``sys_read_inbox`` drain writes that id back as the delivered
    id. A terminal child whose two ids differ was never drained, so its
    result is rebuilt from the child transcript and queued again under the
    same dispatch id, letting the eventual drain close the loop.

    :param server_client: HTTP client connected to the Omnigent server.
    :param parent_id: Parent session whose inbox was recreated, e.g.
        ``"conv_parent123"``.
    :param schedule_wake: Callback that posts the parent wake notice.
    :raises _SubagentRecoveryReadError: When a server read returns a
        non-200; the caller retries on the next drain.
    """
    for child in await _list_child_sessions(server_client, parent_id):
        child_id = child.get("id")
        status = child.get("current_task_status")
        if not isinstance(child_id, str) or not isinstance(status, str):
            continue
        error = child.get("last_task_error")
        interrupted = status == "in_progress" or (
            status == "failed"
            and isinstance(error, dict)
            and error.get("code")
            in {"runner_disconnected", "runner_failed_to_start", RUNNER_PROCESS_CRASH}
        )
        if status not in _SUBAGENT_TERMINAL_STATUSES and not interrupted:
            continue
        existing = get_subagent_work(child_id)
        if (existing is not None and existing.status != "waiting") or (
            child_id in _drained_delivered_subagent_children
        ):
            continue
        raw_labels = child.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        dispatch_id = undelivered_subagent_dispatch_id(labels)
        if dispatch_id is None or (existing is not None and existing.work_id != dispatch_id):
            continue
        output: str | None = None
        if status == "failed":
            error = child.get("last_task_error")
            message = error.get("message") if isinstance(error, dict) else None
            output = message if isinstance(message, str) else None
        elif not interrupted:
            output = await _fetch_latest_assistant_text(server_client, child_id)
        # A forwarded completion or newer dispatch may arrive during the history read.
        if (
            get_subagent_work(child_id) is not existing
            or (existing is not None and existing.status != "waiting")
            or child_id in _drained_delivered_subagent_children
        ):
            continue
        entry = existing or register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=child_id,
            agent=str(child.get("tool") or child.get("agent_name") or "sub-agent"),
            title=str(child.get("session_name") or ""),
            wrapper_label=wrapper_label_from_labels(labels),
            work_id=dispatch_id,
        )
        if interrupted:
            # This dispatch already existed; a local launch timeout cannot judge it.
            entry.status = "waiting"
            entry.child_start_reported = True
            continue
        ack = mark_subagent_work_terminal(child_id, status=status, output=output)
        if ack.delivered_now:
            schedule_wake(entry)


def mark_subagent_work_terminal(
    child_session_id: str,
    *,
    status: str,
    output: str | None,
    only_if_work_id: str | None = None,
    confirmed_completion: bool = False,
    confirmed_cancellation: bool = False,
) -> _SubagentDeliveryAck:
    """
    Mark a sub-agent dispatch terminal and notify the parent inbox.

    A delivered terminal status is final: it is not overturned by a later
    report for the same child (the ``failed``-over-``completed`` edge-race
    exception aside). Distinguishing a confirmed completion from a bare
    quiescence idle is the caller's job (the events route only reports
    ``completed`` for a confirmed turn-end or a legacy harness).

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param status: Terminal status: ``"completed"``, ``"failed"``, or
        ``"cancelled"``.
    :param output: Child output or error text. ``None`` means the
        completion had no assistant text to deliver.
        If an earlier terminal report could not be delivered, a later
        report for the same child replaces the undelivered status and
        output before retrying parent inbox delivery.
    :param only_if_work_id: When set, apply this report only if the current
        entry is still that dispatch. A delayed op (an interrupt's grace-timer
        cancel) bound to the dispatch it was raised for is dropped when a newer
        send has replaced the entry, so an old timer never cancels new work.
    :param confirmed_completion: Whether this ``completed`` report is a
        confirmed turn-end (not a bare quiescence idle). A confirmed
        completion corrects an optimistic cancellation that was already
        delivered or drained for the same dispatch, so a child that survived
        an interrupt still reaches the parent with its real result.
    :param confirmed_cancellation: Whether this ``cancelled`` report is a
        confirmed kill. It marks the dispatch's cancellation final (including
        a delivered or drained provisional entry) so a late survivor
        completion can no longer correct it.
    :returns: Delivery acknowledgement for this terminal report.
    :raises ValueError: If ``status`` is not terminal.
    """
    # A confirmed completion is the only edge that corrects an optimistic
    # cancellation: a surviving child that genuinely fails keeps the cancelled
    # outcome, and a confirmed kill makes the abort final.
    corrects_cancellation = confirmed_completion and status == "completed"
    confirms_cancellation = confirmed_cancellation and status == "cancelled"
    if status not in _SUBAGENT_TERMINAL_STATUSES:
        raise ValueError(
            f"sub-agent terminal status must be one of "
            f"{sorted(_SUBAGENT_TERMINAL_STATUSES)}; got {status!r}"
        )
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        provisional = _provisional_cancelled_subagent_work.get(child_session_id)
        # Only act on a retained record that belongs to the reporting dispatch,
        # matching the dispatch-binding guard on the live-entry path below.
        if provisional is not None and (
            only_if_work_id is None or provisional.work_id == only_if_work_id
        ):
            if confirms_cancellation:
                # A confirmed kill finalizes the abort; the drained-delivery tombstone
                # alone blocks a late survivor correction, so drop the retained entry.
                _provisional_cancelled_subagent_work.pop(child_session_id, None)
            elif corrects_cancellation:
                return _deliver_corrected_completion(provisional, output)
        if child_session_id in _drained_delivered_subagent_children:
            return _SubagentDeliveryAck(
                entry=None,
                delivered=True,
                delivered_now=False,
                reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
            )
        return _SubagentDeliveryAck(
            entry=None,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_UNTRACKED,
        )
    if only_if_work_id is not None and entry.work_id != only_if_work_id:
        # A delayed op raised for an earlier dispatch: a newer send replaced the
        # entry on this reused child session. Drop it untouched so an old
        # interrupt's grace timer can never cancel the new dispatch.
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH,
        )
    if entry.status in _SUBAGENT_TERMINAL_STATUSES:
        if confirms_cancellation and entry.status == "cancelled":
            # A confirmed kill makes the delivered optimistic cancellation
            # final; a late survivor completion can no longer correct it.
            entry.cancellation_confirmed = True
        if (
            corrects_cancellation
            and entry.status == "cancelled"
            and not entry.cancellation_confirmed
            and entry.delivered
        ):
            # The child survived an optimistic cancellation and finished; its
            # confirmed completion corrects the already-delivered record.
            return _deliver_corrected_completion(entry, output)
        # ``failed`` outranks ``completed``: a quiescence-derived ``completed``
        # (the watcher's ``idle`` edge) can be recorded — and delivered — before
        # the turn's real ``failed`` edge lands. The failure must replace it and
        # be re-delivered, or the parent is left believing the turn succeeded
        # and the error text is silently dropped. A parent may act on the false
        # success before the re-delivery arrives — that window is inherent to
        # the edge race; re-delivery is the mitigation, not a prevention.
        if status == "failed" and entry.status == "completed":
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
            entry.delivered = False
            return _deliver_subagent_completion(entry)
        # A child-reported terminal state supersedes the reaper's provisional failure.
        if entry.launch_timed_out and status in ("completed", "failed"):
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
            entry.delivered = False
            entry.launch_timed_out = False
            return _deliver_subagent_completion(entry)
        if entry.delivered:
            return _SubagentDeliveryAck(
                entry=entry,
                delivered=True,
                delivered_now=False,
                reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
            )
        # Only undelivered entries reach here. A late "cancelled" must not
        # downgrade a recorded "completed"/"failed", a trailing "completed" must
        # not launder a "failed", and only a confirmed kill outranks a completion.
        keep_recorded = (
            (status == "cancelled" and entry.status != "cancelled")
            or (status == "completed" and entry.status == "failed")
            or (
                status == "completed"
                and entry.status == "cancelled"
                and entry.cancellation_confirmed
            )
        )
        if not keep_recorded:
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
        return _deliver_subagent_completion(entry)
    entry.status = status
    entry.output = output
    entry.completed_at = time.time()
    if confirms_cancellation:
        entry.cancellation_confirmed = True
    return _deliver_subagent_completion(entry)


def _deliver_corrected_completion(
    cancelled_entry: _SubagentWorkEntry, output: str | None
) -> _SubagentDeliveryAck:
    """
    Overturn an optimistic cancellation with the child's confirmed completion.

    Re-registers the dispatch under its original ``work_id`` (clearing the
    drained-delivery and provisional-cancel tombstones) and delivers the real
    result, noting the cancellation it superseded so the parent-readable line
    can explain the correction.

    :param cancelled_entry: The provisional-cancelled entry being corrected.
    :param output: The surviving child's confirmed completion output.
    :returns: Delivery acknowledgement for the corrected completion.
    """
    entry = register_subagent_work(
        parent_session_id=cancelled_entry.parent_session_id,
        child_session_id=cancelled_entry.child_session_id,
        agent=cancelled_entry.agent,
        title=cancelled_entry.title,
        wrapper_label=cancelled_entry.wrapper_label,
        created_by=cancelled_entry.created_by,
        work_id=cancelled_entry.work_id,
    )
    entry.status = "completed"
    entry.output = output
    entry.completed_at = time.time()
    entry.corrected_status = cancelled_entry.status
    return _deliver_subagent_completion(entry)


def release_evicted_subagent_completion(item: _JsonObject) -> None:
    """
    Unregister a sub-agent completion that a full inbox pushed out unread.

    Mirrors what draining it does, so the dispatch's output is not retained
    after its inbox item is gone. A provisional launch failure is kept so the
    child's real terminal edge can still replace it.

    :param item: The evicted inbox payload.
    :returns: None.
    """
    if item.get("type") != "sub_agent":
        return
    child_session_id = item.get("conversation_id")
    work_id = item.get("work_id")
    if not isinstance(child_session_id, str) or not isinstance(work_id, str):
        return
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None or entry.work_id != work_id or entry.launch_timed_out:
        return
    # A correction clears ``delivered`` and re-queues its replacement; releasing
    # then would detach that replacement. Only the delivery that queued the item
    # may release it.
    if not entry.delivered or item.get("status") != entry.status:
        return
    # The parent never read this item, so record no drained tombstone; a later report delivers.
    unregister_subagent_work(child_session_id, work_id=work_id, remember_drained_delivery=False)


def _deliver_subagent_completion(entry: _SubagentWorkEntry) -> _SubagentDeliveryAck:
    """
    Push a terminal sub-agent payload into the parent session inbox.

    :param entry: Terminal sub-agent work entry to deliver.
    :returns: Delivery acknowledgement describing whether the payload is
        confirmed in the parent inbox.
    """
    if entry.delivered:
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    inbox = _session_inboxes_ref.get(entry.parent_session_id)
    if inbox is None:
        _logger.warning(
            "Sub-agent work completed but parent inbox is missing; parent=%s child=%s",
            entry.parent_session_id,
            entry.child_session_id,
        )
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_MISSING_PARENT_INBOX,
        )
    output = entry.output
    if output is None:
        # Only a completion needs the explicit no-output marker; a cancelled
        # dispatch legitimately has nothing to report.
        output = (
            "[System: sub-agent completed with no output]" if entry.status == "completed" else ""
        )
    item: _JsonObject = {
        "type": "sub_agent",
        "work_id": entry.work_id,
        "task_id": entry.child_session_id,
        "handle_id": entry.child_session_id,
        "conversation_id": entry.child_session_id,
        "tool_name": entry.agent,
        "agent": entry.agent,
        "title": entry.title,
        "status": entry.status,
        "output": output,
    }
    if entry.corrected_status is not None:
        item["corrected_status"] = entry.corrected_status
    if entry.follow_up:
        item["follow_up"] = True
    bounded_put(
        inbox,
        item,
        cap=INBOX_CAP,
        what="sub-agent inbox",
        session_id=entry.parent_session_id,
        on_evict=release_evicted_subagent_completion,
    )
    entry.delivered = True
    return _SubagentDeliveryAck(
        entry=entry,
        delivered=True,
        delivered_now=True,
        reason=_SUBAGENT_DELIVERY_DELIVERED,
    )


def reap_stalled_subagent_launches(
    *,
    now: float | None = None,
    timeout_s: float | None = None,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
) -> list[_SubagentWorkEntry]:
    """
    Fail sub-agent dispatches stuck in ``launching`` beyond the liveness budget.

    A dispatch with no running/waiting/terminal status acknowledgment can
    otherwise remain pending forever. The same budget bounds a ``running``
    dispatch armed by :func:`arm_subagent_child_start_timeout` whose child
    has not reported a start. Missing acknowledgment does not prove
    that the child process never started. Each reaped entry is
    marked ``failed`` and its failure is delivered to the parent inbox through
    ``mark_terminal``.

    :param now: Clock override for tests, e.g. ``time.time()``.
    :param timeout_s: Budget override for tests; defaults to
        :func:`resolve_subagent_launch_timeout_s`.
    :param mark_terminal: Terminal-delivery callback. Production passes the
        app's ``mark_subagent_terminal_and_wake`` seam so the reaped failure
        also schedules the parent wake POST — the sole signal that rouses an
        idle parent to drain its inbox. Defaults to the inbox-only
        :func:`mark_subagent_work_terminal`.
    :returns: The entries that were failed by this sweep.
    """
    budget = resolve_subagent_launch_timeout_s() if timeout_s is None else timeout_s
    if budget <= 0:
        return []
    deliver = mark_subagent_work_terminal if mark_terminal is None else mark_terminal
    current = time.time() if now is None else now
    reaped: list[_SubagentWorkEntry] = []
    for entry in list(_subagent_work_by_child.values()):
        if entry.status == "launching":
            waited = current - entry.created_at
            stall = "stuck in launching"
            failure = (
                f"Error: no start acknowledgment for sub-agent {entry.agent!r} "
                f"title {entry.title!r} within {budget:.0f}s of dispatch."
            )
        elif entry.status == "running" and entry.awaiting_child_start_since is not None:
            waited = current - entry.awaiting_child_start_since
            stall = "accepted its prompt but reported no turn start"
            failure = (
                f"Error: sub-agent {entry.agent!r} title {entry.title!r} accepted its "
                f"prompt but reported no turn start within {budget:.0f}s."
            )
        else:
            continue
        if waited < budget:
            continue
        _logger.warning(
            "Sub-agent dispatch %s for %.0fs; failing it: parent=%s child=%s",
            stall,
            waited,
            entry.parent_session_id,
            entry.child_session_id,
        )
        entry.launch_timed_out = True
        entry.awaiting_child_start_since = None
        deliver(
            entry.child_session_id,
            status="failed",
            output=(
                f"{failure} The child may still be running; inspect its session before retrying."
            ),
        )
        reaped.append(entry)
    return reaped


async def run_subagent_launch_reaper(
    *,
    interval_s: float = SUBAGENT_LAUNCH_REAP_INTERVAL_S,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    reconcile_pending: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """
    Periodically fail stalled sub-agent dispatches via :func:`reap_stalled_subagent_launches`.

    Runs until cancelled; started by the runner entrypoint alongside the
    process manager. Sweep errors are logged and never end the loop.

    :param interval_s: Seconds between sweeps, e.g. ``30.0``.
    :param mark_terminal: Terminal-delivery callback forwarded to each sweep;
        the entrypoint passes the app's wake-scheduling seam so a reaped
        failure wakes the parent, not just its inbox.
    :param reconcile_pending: Refresh recovered work awaiting remote completion.
    :returns: None.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            reap_stalled_subagent_launches(mark_terminal=mark_terminal)
            if reconcile_pending is not None:
                await reconcile_pending()
        except Exception:  # the sweep is a backstop; never die.
            _logger.warning("sub-agent launch reaper sweep failed", exc_info=True)


async def _wake_retry_sleep(seconds: float) -> None:
    """
    Sleep between sub-agent wake-POST retries.

    Indirection point so tests can stub the backoff without clobbering the
    process-wide ``asyncio.sleep`` (the ``no-global-asyncio-patch`` lint
    hook bans patching the module singleton).

    :param seconds: Seconds to wait before the next retry, e.g. ``0.5``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


def _wake_post_is_retryable(exc: httpx.HTTPError) -> bool:
    """
    Return whether a failed wake POST should be retried.

    Transport-level failures (connect/read errors, timeouts) are always
    retryable. A non-2xx response surfaces as :class:`httpx.HTTPStatusError`:
    5xx statuses are transient (notably the 503 ``RUNNER_UNAVAILABLE`` that
    Omnigent returns while the parent's runner tunnel is reconnecting), as
    are a few 4xx codes; every other 4xx is a permanent client-side rejection
    that retrying cannot fix.

    :param exc: HTTP error raised by the wake POST or ``raise_for_status``,
        e.g. an ``httpx.HTTPStatusError`` wrapping a 503 response.
    :returns: ``True`` if a bounded retry is worthwhile, else ``False``.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        # Transport failure — the POST may never have reached Omnigent.
        return True
    status_code = exc.response.status_code
    if status_code >= 500:
        return True
    return status_code in _WAKE_POST_TRANSIENT_4XX


async def _deliver_subagent_wake_post(
    server_client: httpx.AsyncClient,
    parent_id: str,
    notice: str,
    *,
    created_by: str | None = None,
    stable_id: str | None = None,
) -> bool:
    """
    POST a sub-agent wake notice with a bounded retry on transient failure.

    httpx does not raise on a non-2xx response, so a real 503
    ``RUNNER_UNAVAILABLE`` JSON response (routine while the parent's runner
    tunnel reconnects) would otherwise be treated as a successful delivery.
    This calls ``raise_for_status`` to turn any non-2xx into a failure and
    retries transient failures up to :data:`_WAKE_POST_MAX_ATTEMPTS` with
    exponential backoff, because the wake is the sole delivery signal for
    the last child of a fan-out. Permanent 4xx rejections stop immediately.
    A 429 is waited out first, for up to :data:`_WAKE_POST_RATE_LIMIT_BUDGET_S`,
    and one that outlasts that wait fails without further retries.

    :param server_client: Omnigent HTTP client for the runner subprocess.
    :param parent_id: Parent session to wake, e.g. ``"conv_parent123"``.
    :param notice: The ``[System: ...]`` notice text to inject.
    :param created_by: Human actor that dispatched the completed child
        turn, if known.
    :param stable_id: The trigger's identity, reused across redelivery calls. If omitted,
        one identity is allocated for this call's retry loop.
    :returns: ``True`` if a 2xx was confirmed, ``False`` if every attempt
        failed (transport error, timeout, or non-2xx response).
    """
    from omnigent.util.http_retry import wait_out_rate_limits

    stable_id = stable_id or uuid.uuid4().hex
    attribution_created_by = created_by
    for attempt in range(1, _WAKE_POST_MAX_ATTEMPTS + 1):
        try:
            # A 429 comes before the server parks the POST at an ASK gate, so
            # re-sending the same stable_id can't raise a second approval card.
            resp = await wait_out_rate_limits(
                functools.partial(
                    server_client.post,
                    f"/v1/sessions/{parent_id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "stable_id": stable_id,
                            "content": [{"type": "input_text", "text": notice}],
                        },
                        **(
                            {"created_by": attribution_created_by}
                            if attribution_created_by is not None
                            else {}
                        ),
                    },
                    # The server gates this injected wake at the parent's REQUEST
                    # phase, which can PARK on a human ASK (e.g. session_cost_budget)
                    # for up to the deciding policy's ``ask_timeout`` (default one
                    # day). A 30s read budget severed that park after 30s → the
                    # TimeoutError below retried → each retry re-posted the notice
                    # and parked ANOTHER gate → duplicate approval cards, and the
                    # gate never cleanly blocked. Hold the read budget at one day so
                    # this POST waits for the real verdict (one held connection, one
                    # card); fast connect so an unreachable parent runner still
                    # fails out into the bounded retry below.
                    timeout=_ASK_GATE_DELIVERY_TIMEOUT,
                ),
                budget_s=_WAKE_POST_RATE_LIMIT_BUDGET_S,
            )
            if resp.status_code == 429:
                # Still rate limited after the whole wait: the bounded retries
                # below are for 5xx and transport failures, not to stack on it.
                _logger.debug(
                    "Sub-agent wake POST for parent=%s still rate limited after %.0fs",
                    parent_id,
                    _WAKE_POST_RATE_LIMIT_BUDGET_S,
                    extra={"session_id": runner_primary_session_id()},
                )
                return False
            # Treat a non-2xx RESPONSE (e.g. a genuine 503 JSONResponse) as a
            # failure — httpx does not raise on status by itself.
            resp.raise_for_status()
            return True
        except (TimeoutError, httpx.HTTPError) as exc:
            if (
                attribution_created_by is not None
                and isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 403
            ):
                _logger.debug(
                    "Sub-agent wake POST attribution rejected for parent=%s; "
                    "retrying without actor",
                    parent_id,
                    extra={"session_id": runner_primary_session_id()},
                )
                attribution_created_by = None
                continue
            last_attempt = attempt >= _WAKE_POST_MAX_ATTEMPTS
            retryable = isinstance(exc, asyncio.TimeoutError) or _wake_post_is_retryable(exc)
            _logger.debug(
                "Sub-agent wake POST attempt %d/%d for parent=%s failed (retryable=%s): %r",
                attempt,
                _WAKE_POST_MAX_ATTEMPTS,
                parent_id,
                retryable,
                exc,
                extra={"session_id": runner_primary_session_id()},
            )
            if last_attempt or not retryable:
                return False
            delay_s = min(
                _WAKE_POST_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
                _WAKE_POST_RETRY_MAX_DELAY_S,
            )
            await _wake_retry_sleep(delay_s)
    return False


def _subagent_delivery_not_confirmed_response(
    ack: _SubagentDeliveryAck,
    *,
    is_runner_known_subagent: bool,
) -> JSONResponse | None:
    """
    Build a 503 response when a known sub-agent result was not delivered.

    Top-level sessions also post terminal status but have no parent inbox, so
    an untracked status remains a no-op unless the runner knows this session
    was created as a sub-agent. For known sub-agents, Omnigent must not receive a
    2xx acknowledgement unless the terminal payload is confirmed in the
    parent's inbox — except a tracked entry whose parent is itself a
    sub-agent, which ``post_session_events`` acknowledges before calling here;
    the entry is retained and delivered only if this runner ever creates that
    parent's inbox.

    :param ack: Delivery acknowledgement returned by
        ``mark_subagent_work_terminal``.
    :param is_runner_known_subagent: Whether runner session state identifies
        the status sender as a sub-agent child.
    :returns: A 503 JSON response when delivery is not confirmed, or ``None``
        when the status can be acknowledged.
    """
    if ack.delivered:
        return None
    if ack.reason == _SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH:
        # A delayed op intentionally dropped because a newer send replaced the
        # dispatch: acknowledge so the forwarder does not retry, and never touch
        # the newer dispatch. Not a delivery failure.
        return None
    if ack.entry is None and not is_runner_known_subagent:
        return None
    reason = _SUBAGENT_DELIVERY_MISSING_WORK_ENTRY if ack.entry is None else ack.reason
    detail_by_reason = {
        _SUBAGENT_DELIVERY_MISSING_WORK_ENTRY: (
            "Sub-agent terminal status arrived, but the runner has no "
            "tracked work entry to deliver to the parent inbox."
        ),
        _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX: (
            "Sub-agent terminal status arrived, but the parent inbox is missing on this runner."
        ),
    }
    detail = detail_by_reason[reason]
    return JSONResponse(
        status_code=503,
        content={
            "error": "subagent_delivery_not_confirmed",
            "reason": reason,
            "detail": detail,
        },
    )


def _format_subagent_wake_notice(
    *, agent: str, title: str, status: str, pending: int | None, follow_up: bool = False
) -> str:
    """
    Build the framework notice that wakes a parent after a child finishes.

    :param agent: Sub-agent name from the parent spec, e.g. ``"researcher"``.
    :param title: Child instance title supplied at dispatch, e.g. ``"auth"``.
    :param status: Terminal child status, e.g. ``"completed"``, ``"failed"``,
        or ``"cancelled"``.
    :param pending: Undrained result count, or ``None`` for retry-stable notice text.
    :param follow_up: Whether the finished turn was started directly in the
        child's own session rather than dispatched by the parent.
    :returns: A ``[System: ...]`` notice string, e.g. ``"[System: sub-agent
        researcher/auth finished (completed) — 1 result waiting in inbox. Call
        sys_read_inbox to collect.]"``.
    """
    noun = "result" if pending == 1 else "results"
    waiting = noun if pending is None else f"{pending} {noun}"
    # Kept before "finished (status)" so clients still read it as a wake notice.
    turn = " (follow-up turn started in its own session)" if follow_up else ""
    return (
        f"[System: sub-agent {agent}/{title}{turn} finished ({status}) — "
        f"{waiting} waiting in inbox. Call sys_read_inbox to collect.]"
    )


def _format_async_result_wake_notice(
    *, handle_id: str, tool_name: str, status: str, pending: int | None
) -> str:
    """
    Build the framework notice that wakes a session after a background task finishes.

    :param handle_id: The ``sys_call_async`` handle, e.g. ``"handle_0123456789ab"``.
    :param tool_name: The dispatched tool, e.g. ``"sys_os_shell"``.
    :param status: Terminal task status, e.g. ``"completed"`` or ``"failed"``.
    :param pending: Undrained result count, or ``None`` for retry-stable notice text.
    :returns: A ``[System: ...]`` notice string, e.g. ``"[System: background task
        handle_0123456789ab (sys_os_shell) finished (completed) — 1 result waiting
        in inbox. Call sys_read_inbox to collect.]"``.
    """
    noun = "result" if pending == 1 else "results"
    waiting = noun if pending is None else f"{pending} {noun}"
    return (
        f"[System: background task {handle_id} ({tool_name}) finished ({status}) — "
        f"{waiting} waiting in inbox. Call sys_read_inbox to collect.]"
    )


# Max length of a child message preview mirrored to the parent stream.
# Matches the server-side ``_latest_message_preview`` truncation so the
# live runner-pushed preview and the snapshot preview look the same.
_CHILD_PREVIEW_MAX_CHARS = 150


@dataclasses.dataclass
class _ChildParentMeta:
    """Fan-out metadata for one child sub-agent session.

    Lets the runner mirror a child's status/preview deltas onto the
    PARENT's SSE stream — the child's own relay isn't running when only
    the parent is viewed, and the runner runs the child turn (affinity).

    :param parent_id: Parent session id whose stream receives the deltas.
    :param title: Child title ``"{tool}:{session_name}"`` — carried in
        status deltas so even a cold update has a display name.
    :param tool: Sub-agent type, e.g. ``"researcher"``.
    :param session_name: Sub-agent instance name, e.g. ``"auth"``.
    :param last_busy: Last busy value fanned out, used to coalesce
        duplicate status deltas. ``None`` until first publish.
    :param last_task_status: Last child-rail task status fanned out, e.g.
        ``"completed"``. Tracked separately so ``idle`` → ``failed`` emits
        even though both states are non-busy.
    :param last_error: Last child failure detail fanned out, used to emit a
        new parent update when only the error changes, and to clear stale
        errors on a later running/waiting edge.
    """

    parent_id: str
    title: str
    tool: str
    session_name: str
    last_busy: bool | None = None
    last_task_status: str | None = None
    last_error: tuple[str, str] | None = None


# child_session_id -> :class:`_ChildParentMeta`. Populated at spawn (see
# tool_dispatch._execute_subagent_tool), dropped when the child ends.
_child_session_parents: dict[str, _ChildParentMeta] = {}


def register_child_session(
    child_session_id: str,
    *,
    parent_session_id: str,
    title: str,
    tool: str,
    session_name: str,
) -> None:
    """
    Record a child→parent mapping for SSE status/preview fan-out.

    :param child_session_id: Child session id, e.g. ``"conv_child123"``.
    :param parent_session_id: Parent session id whose stream should
        receive the child's deltas, e.g. ``"conv_parent987"``.
    :param title: Child title, ``"{tool}:{session_name}"``.
    :param tool: Sub-agent type, e.g. ``"researcher"``.
    :param session_name: Sub-agent instance name, e.g. ``"auth"``.
    """
    _child_session_parents[child_session_id] = _ChildParentMeta(
        parent_id=parent_session_id,
        title=title,
        tool=tool,
        session_name=session_name,
    )


def unregister_child_session(child_session_id: str) -> None:
    """
    Drop a child→parent mapping when the child session ends.

    :param child_session_id: Child session id to forget.
    """
    _child_session_parents.pop(child_session_id, None)


def _session_status_to_task_status(status: object) -> str | None:
    """
    Map a ``session.status`` value to a child summary ``current_task_status``.

    The two vocabularies differ (session status vs. task status); this
    keeps the child rail's status text roughly in sync as ``busy`` flips.

    :param status: A ``session.status`` value, e.g. ``"running"``.
    :returns: ``"launching"`` / ``"in_progress"`` / ``"completed"`` /
        ``"failed"`` / ``"cancelled"``, or ``None`` for an unrecognized status (caller
        omits the field).
    """
    if status == "launching":
        return "launching"
    if status in ("running", "waiting"):
        return "in_progress"
    if status == "idle":
        return "completed"
    if status in ("failed", "cancelled"):
        return str(status)
    return None


def _truncate_child_preview(text: str) -> str:
    """
    Truncate a child message preview to the cap with an ellipsis.

    Matches the server-side ``_latest_message_preview`` truncation so the
    live runner-pushed preview and the snapshot preview look the same.

    :param text: The child's latest assistant reply text.
    :returns: ``text`` truncated to :data:`_CHILD_PREVIEW_MAX_CHARS` with
        a trailing ellipsis when longer, else ``text`` unchanged.
    """
    if len(text) > _CHILD_PREVIEW_MAX_CHARS:
        return text[:_CHILD_PREVIEW_MAX_CHARS].rstrip() + "…"
    return text


# Module-level ref to _session_inboxes. Populated inside create_runner_app;
# used by the sub-agent work registry to deliver completions to the parent.
_session_inboxes_ref: dict[str, asyncio.Queue[_JsonObject]] = {}
