"""Runner-local registry for asynchronous sub-agent dispatches.

Tracks each ``sys_session_send`` dispatch from launch to terminal status,
delivers terminal results to the parent session inbox, wakes the parent,
recovers undrained results after a runner restart, and records the
child→parent mapping used to mirror child status onto the parent stream.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import functools
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

import httpx
from cachetools import LRUCache
from fastapi.responses import JSONResponse

from omnigent._wrapper_labels import ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.debug_logging import runner_primary_session_id
from omnigent.errors import ErrorCode
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.bounded_queue import INBOX_CAP, bounded_put
from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.runner.policy_proxy import _ASK_GATE_DELIVERY_TIMEOUT
from omnigent.server.schemas import ChildQuestionWake
from omnigent.util.json_types import JsonObject as _JsonObject

_question_deliveries: LRUCache[tuple[str, str], bool] = LRUCache(maxsize=4096)


def enqueue_child_question(parent_id: str, payload: _JsonObject) -> str | None:
    """Queue a bounded, nonterminal question once per delivery generation."""
    inbox = _session_inboxes_ref.get(parent_id)
    generation = payload.get("generation")
    deadline = payload.get("parent_deadline")
    if (
        inbox is None
        or not isinstance(generation, str)
        or not generation
        or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline)
        or deadline <= time.time()
        or not all(
            isinstance(payload.get(key), str) and payload[key]
            for key in ("conversation_id", "elicitation_id")
        )
        or not isinstance(payload.get("questions"), list)
        or not payload["questions"]
        or len(json.dumps(payload).encode("utf-8")) > 20000
    ):
        return None
    key = (parent_id, generation)
    if key in _question_deliveries:
        return "duplicate"
    bounded_put(
        inbox,
        dict(payload),
        cap=INBOX_CAP,
        what="child question inbox",
        session_id=parent_id,
        on_evict=release_evicted_subagent_completion,
    )
    _question_deliveries[key] = True
    return "queued"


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

# ``data.origin`` of a deferred wake that names its
# actor. The server records such a wake as a notice, without running it, once that actor
# can no longer edit the session, and answers with ``DEFERRED_WAKE_NOT_RUN_KEY`` set.
DEFERRED_WAKE_ORIGIN = "deferred_wake"
DEFERRED_WAKE_NOT_RUN_KEY = "actor_without_edit"


class WakeOutcome(enum.Enum):
    """How the server answered a wake POST."""

    DELIVERED = "delivered"
    # Recorded as a notice and not run: the actor it names can no longer edit the session.
    NOT_RUN = "not_run"
    FAILED = "failed"
    INELIGIBLE = "ineligible"


class _WakeIneligible(Exception):
    """The question stopped being eligible before a wake could be sent."""


def wake_response_not_run(resp: httpx.Response) -> bool:
    """Whether the server recorded a deferred wake as a notice instead of running it."""
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get(DEFERRED_WAKE_NOT_RUN_KEY) is True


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


@dataclasses.dataclass(eq=False)
class MessageSendHold:
    """
    A ``sys_session_message`` send to an own child whose answer is pending.

    :param start_work_id: The child's dispatch when the send began, if any.
    :param turns: Turns of the child begun since the send began: a runner turn's epoch,
        or a native edge's response id.
    :param status: Terminal status of the held report, if one arrived.
    :param replay: Re-delivers the held report once a dispatch can take it.
    :param kept_turn: The turn whose report is held, if any.
    :param unkept_report: Whether a report of the child arrived that this send didn't keep,
        delivered or dropped, which may have been the message's own turn ending.
    """

    start_work_id: str | None
    turns: set[int | str] = dataclasses.field(default_factory=set)
    status: str | None = None
    replay: Callable[[], object] | None = None
    kept_turn: int | str | None = None
    unkept_report: bool = False


# In memory only, and ended by the send that began it, so it needs no teardown.
_message_send_holds: dict[str, list[MessageSendHold]] = {}
# The last few turns each own child reported ended, with the dispatch each settled, dropped
# with the child: a replayed start never joins a later send, nor a retry a newer dispatch.
_ended_message_turns: dict[str, dict[int | str, str | None]] = {}
_ENDED_MESSAGE_TURNS_KEPT = 8
# Own children's last few reports refused for want of a dispatch, by the id their forwarder
# gives a report and its retries, dropped with the child: a retry, however late, is told by
# that id from any newer report.
_refused_message_reports: dict[str, dict[str, None]] = {}
# Once a report of a child is refused, the dispatch that took each of its last few reports, by
# report id, and each turn recovery read from its transcript, by response id: a retry of one
# is a repeat that dispatch answers.
_taken_reports: dict[str, dict[tuple[str, str], str]] = {}
# Refused turns' retries delivered on entries of their own, by work id, until their inbox
# item leaves: wake recovery still finds them, and their drain writes no dispatch's receipt.
_undrained_refused_retries: dict[str, _SubagentWorkEntry] = {}


def begin_message_send_hold(child_session_id: str) -> MessageSendHold:
    """Start holding the child's dropped turn reports for a message send in flight."""
    entry = _subagent_work_by_child.get(child_session_id)
    hold = MessageSendHold(start_work_id=entry.work_id if entry is not None else None)
    _message_send_holds.setdefault(child_session_id, []).append(hold)
    return hold


def note_message_turn_started(child_session_id: str, turn: int | str | None) -> None:
    """Record a turn of the child that began while its message sends are in flight."""
    if turn is None or turn in _ended_message_turns.get(child_session_id, ()):
        return
    for hold in _message_send_holds.get(child_session_id, ()):
        hold.turns.add(turn)


def note_message_turn_ended(
    child_session_id: str, turn: int | str | None, work_id: str | None
) -> None:
    """Remember that an own child's turn reported its end, to dispatch ``work_id``."""
    if turn is None or child_session_id not in _child_session_parents:
        return
    ended = _ended_message_turns.setdefault(child_session_id, {})
    ended.pop(turn, None)
    ended[turn] = work_id
    if len(ended) > _ENDED_MESSAGE_TURNS_KEPT:
        del ended[next(iter(ended))]


def note_message_report_refused(
    child_session_id: str, report_id: str, turn: int | str | None
) -> None:
    """Remember that an own child's report *report_id* was refused for want of a dispatch.

    A turn already ended needs no refusal: its retry settles no later dispatch.
    """
    if child_session_id not in _child_session_parents:
        return
    if turn is not None and turn in _ended_message_turns.get(child_session_id, {}):
        return
    refused = _refused_message_reports.setdefault(child_session_id, {})
    if report_id in refused:
        return
    refused[report_id] = None
    if len(refused) > _ENDED_MESSAGE_TURNS_KEPT:
        del refused[next(iter(refused))]


def refused_report_pending(child_session_id: str, report_id: str) -> bool:
    """Whether the child's report *report_id* was refused and may still be retried."""
    return report_id in _refused_message_reports.get(child_session_id, {})


def note_report_taken(child_session_id: str, key: tuple[str, str], work_id: str) -> None:
    """Remember that dispatch *work_id* took a report, delivered yet or not, once a report of the
    child is refused: ``("report", id)`` by the event route, or ``("response", id)`` for
    the turn recovery read from the child's transcript, ``""`` when that names none."""
    if child_session_id not in _refused_message_reports:
        return
    taken = _taken_reports.setdefault(child_session_id, {})
    taken.pop(key, None)
    taken[key] = work_id
    if len(taken) > _ENDED_MESSAGE_TURNS_KEPT:
        del taken[next(iter(taken))]


def report_taken_by(child_session_id: str, report_id: str, response_id: object) -> str | None:
    """The dispatch that took report *report_id*, or recovered the turn its *response_id*
    names, once a report of the child is refused."""
    if child_session_id not in _refused_message_reports:
        return None
    taken = _taken_reports.get(child_session_id, {})
    named = isinstance(response_id, str) and response_id
    by_turn = taken.get(("response", response_id)) if named else None
    return taken.get(("report", report_id)) or by_turn


def refused_retry_needs_own_entry(
    child_session_id: str, report_id: str, response_id: object
) -> bool:
    """Whether a refused report's retry needs an entry of its own: the report found none, so
    any entry now, or a drained one, came after it. A retry that can't be told from the turn
    recovery read for the child's latest dispatch settles that dispatch."""
    entry = _subagent_work_by_child.get(child_session_id)
    later = entry is not None or child_session_id in _drained_delivered_subagent_children
    report_turn = native_turn_response_id(response_id)
    # Only codex turn ids name the same turn on a report and on its transcript items.
    unmatched_read = any(
        kind == "response"
        and (entry is None or work_id == entry.work_id)
        and (report_turn is None or native_turn_response_id(read) is None)
        for (kind, read), work_id in _taken_reports.get(child_session_id, {}).items()
    )
    return later and refused_report_pending(child_session_id, report_id) and not unmatched_read


def deliver_refused_retry(
    child_session_id: str, status: str, output: str | None
) -> _SubagentDeliveryAck:
    """Deliver a refused turn's retry on an entry of its own under the child's parent, as a
    message registers one, leaving the child's dispatch as it is."""
    parent = _child_session_parents[child_session_id]
    current = _subagent_work_by_child.get(child_session_id)
    entry = _SubagentWorkEntry(
        parent_session_id=parent.parent_id,
        child_session_id=child_session_id,
        work_id=new_subagent_work_id(),
        agent=parent.tool,
        title=parent.session_name,
        wrapper_label=current.wrapper_label if current is not None else None,
        status=status,
        output=output,
        completed_at=time.time(),
    )
    ack = _deliver_subagent_completion(entry)
    if ack.delivered:
        # Its refusal stays, so the route's take answers its repeat.
        _undrained_refused_retries[entry.work_id] = entry
    return ack


def undrained_refused_retries(parent_session_id: str) -> list[_SubagentWorkEntry]:
    """The parent's refused turns' retries delivered on entries of their own, still unread."""
    return [
        entry
        for entry in _undrained_refused_retries.values()
        if entry.parent_session_id == parent_session_id
    ]


def forget_refused_retry(work_id: object, status: object) -> bool:
    """Forget a refused turn's retry whose latest inbox item, of *status*, left the inbox;
    whether it was one. An item a correction replaced leaves the retry for the newer one."""
    retry = _undrained_refused_retries.get(work_id) if isinstance(work_id, str) else None
    if retry is not None and retry.status == status:
        del _undrained_refused_retries[retry.work_id]
    return retry is not None


def settle_refused_retry(
    child_session_id: str, taken_by: str | None, *, status: str, output: str | None
) -> _SubagentDeliveryAck | None:
    """Settle a report on the still unread entry of its own, *taken_by*, that took it, as a
    dispatch's entry takes a later report; ``None`` when no such entry took it."""
    retry = _undrained_refused_retries.get(taken_by) if taken_by is not None else None
    if retry is None or retry.child_session_id != child_session_id:
        return None
    # It is no dispatch, so no cancellation correction re-registers it as one.
    return _settle_terminal_entry(
        retry,
        status=status,
        output=output,
        corrects_cancellation=False,
        confirms_cancellation=False,
    )


def stale_message_turn_ack(
    child_session_id: str, turn: int | str | None, taken_by: str | None = None
) -> _SubagentDeliveryAck | None:
    """Acknowledge, unapplied, a report of a turn that ended on a dispatch since replaced, or a
    report that dispatch *taken_by*, since replaced, took."""
    ended = _ended_message_turns.get(child_session_id, {})
    if turn is not None and turn in ended:
        taken_by = ended[turn]
    elif taken_by is None:
        return None
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None or entry.work_id == taken_by:
        return None
    return _SubagentDeliveryAck(
        entry=None,
        delivered=True,
        delivered_now=False,
        reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
    )


def end_message_send_hold(child_session_id: str, hold: MessageSendHold) -> None:
    """Stop holding reports for one send; a report still held stays dropped."""
    holds = _message_send_holds.get(child_session_id, [])
    if hold in holds:
        holds.remove(hold)
    if not holds:
        _message_send_holds.pop(child_session_id, None)


def hold_turn_report(
    child_session_id: str,
    ack: _SubagentDeliveryAck,
    *,
    status: str,
    turn: int | str | None,
    replay: Callable[[], object],
) -> None:
    """
    Keep a report the registry dropped for the first message send that saw its turn begin.

    A report of any other turn stays dropped, as a repeat of one already delivered is, and
    a delivered one stays delivered. Each send that doesn't keep the report is marked, and
    a turn kept or delivered leaves every other send, so its repeat stays dropped. A turn
    delivered after a send kept its report drops that report: the parent already has it.
    """
    holds = _message_send_holds.get(child_session_id, ())
    dropped = not ack.delivered_now and ack.reason in (
        _SUBAGENT_DELIVERY_UNTRACKED,
        _SUBAGENT_DELIVERY_ALREADY_DELIVERED,
    )
    # ``failed`` outranks a held ``completed``, as on a live entry.
    keeper = next(
        (
            hold
            for hold in holds
            if dropped
            and turn in hold.turns
            and (hold.replay is None or (hold.status == "completed" and status == "failed"))
        ),
        None,
    )
    if keeper is not None:
        keeper.status, keeper.replay = status, replay
        keeper.kept_turn = turn
    for hold in holds:
        if hold is not keeper:
            hold.unkept_report = True
            if turn is not None and (keeper is not None or ack.delivered_now):
                hold.turns.discard(turn)
            if turn is not None and ack.delivered_now and hold.kept_turn == turn:
                hold.status = hold.replay = hold.kept_turn = None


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


def native_turn_response_id(response_id: object) -> str | None:
    """Return a native status edge's response id when it names one turn, else ``None``."""
    if not isinstance(response_id, str) or not response_id.startswith("codex_"):
        return None
    return response_id if response_id != "codex_" else None


def note_subagent_child_start_reported(
    child_session_id: str, *, response_id: str | None = None
) -> None:
    """Record real native start evidence, retaining its existing response identity."""
    response_id = native_turn_response_id(response_id)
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
    response_id = native_turn_response_id(response_id)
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
    for work_id, retry in list(_undrained_refused_retries.items()):
        if session_id in (retry.parent_session_id, retry.child_session_id):
            del _undrained_refused_retries[work_id]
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
) -> tuple[str, object] | None:
    """
    Return the newest assistant message text of a session, reading newest first.

    :param server_client: HTTP client connected to the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_child456"``.
    :returns: Joined text blocks of the newest assistant message (empty when
        that message carries no text, matching live delivery), with that
        message's ``response_id``; or ``None`` when the transcript holds no
        assistant message.
    :raises _SubagentRecoveryReadError: When a page read fails.
    """
    params: dict[str, str] = {"limit": "100", "order": "desc"}
    while True:
        page = await _get_recovery_page(server_client, f"/v1/sessions/{session_id}/items", params)
        for item in page.get("data", []):
            if item.get("type") != "message" or item.get("role") != "assistant":
                continue
            text = "\n".join(
                block["text"]
                for block in item.get("content", [])
                if block.get("type") in {"output_text", "text"} and block.get("text")
            )
            return text, item.get("response_id")
        if not page.get("has_more") or not page.get("last_id"):
            return None
        params["after"] = page["last_id"]


async def _recover_subagent_results_from_server(
    *,
    server_client: httpx.AsyncClient,
    parent_id: str,
    schedule_wake: Callable[[_SubagentWorkEntry], None],
) -> bool:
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
    :returns: Whether every candidate fit without evicting unread results.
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
        response_id: object = None
        if status == "failed":
            error = child.get("last_task_error")
            message = error.get("message") if isinstance(error, dict) else None
            output = message if isinstance(message, str) else None
        elif not interrupted and (
            latest := await _fetch_latest_assistant_text(server_client, child_id)
        ):
            output, response_id = latest
        # A forwarded completion or newer dispatch may arrive during the history read.
        if (
            get_subagent_work(child_id) is not existing
            or (existing is not None and existing.status != "waiting")
            or child_id in _drained_delivered_subagent_children
        ):
            continue
        inbox = _session_inboxes_ref.get(parent_id)
        if not interrupted and (inbox is None or inbox.qsize() >= INBOX_CAP):
            return False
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
        # The turn read may be a refused report's, whose retry must then not deliver it again.
        read = response_id if isinstance(response_id, str) else ""
        note_report_taken(child_id, ("response", read), entry.work_id)
        if ack.delivered_now:
            schedule_wake(entry)
    return True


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
        return _settle_terminal_entry(
            entry,
            status=status,
            output=output,
            corrects_cancellation=corrects_cancellation,
            confirms_cancellation=confirms_cancellation,
        )
    entry.status = status
    entry.output = output
    entry.completed_at = time.time()
    if confirms_cancellation:
        entry.cancellation_confirmed = True
    return _deliver_subagent_completion(entry)


def _settle_terminal_entry(
    entry: _SubagentWorkEntry,
    *,
    status: str,
    output: str | None,
    corrects_cancellation: bool,
    confirms_cancellation: bool,
) -> _SubagentDeliveryAck:
    """Apply a later terminal report to an entry already terminal, by terminal precedence."""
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
        or (status == "completed" and entry.status == "cancelled" and entry.cancellation_confirmed)
    )
    if not keep_recorded:
        entry.status = status
        entry.output = output
        entry.completed_at = time.time()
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
    if forget_refused_retry(work_id, item.get("status")):
        return
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None or entry.work_id != work_id or entry.launch_timed_out:
        return
    # A correction clears ``delivered`` and re-queues its replacement; releasing
    # then would detach that replacement. Only the delivery that queued the item
    # may release it.
    if not entry.delivered or item.get("status") != entry.status:
        return
    _subagent_recovery_done.discard(entry.parent_session_id)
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


@dataclasses.dataclass(frozen=True)
class _ChildDispatchState:
    """The server's view of one dispatched child, as the launch reaper reads it.

    :param status: The child's ``current_task_status``, e.g. ``"in_progress"``
        or ``"completed"``; ``None`` when the listing omitted it.
    :param dispatch_id: The child's undelivered dispatch id, or ``None`` when
        its result was already drained or it carries no dispatch label.
    """

    status: str | None
    dispatch_id: str | None


# Reads every tracked child of one parent from the sessions API, keyed by child
# session id. The reaper calls it only for dispatches that already expired.
ChildDispatchStatesReader = Callable[[str], Awaitable[Mapping[str, _ChildDispatchState]]]


def _launch_timeout_is_judgeable(
    entry: _SubagentWorkEntry, state: _ChildDispatchState | None
) -> bool:
    """
    Whether a local launch timeout is still the best available verdict.

    A missing start acknowledgment does not prove the child never started, so
    the expired dispatch is only failed when the server gives no better answer.
    When the server still holds this dispatch's undrained result, recovery can
    deliver the real outcome and the local timeout must stand aside, exactly as
    :func:`_recover_subagent_results_from_server` already does for a dispatch
    interrupted by a runner restart.

    :param entry: The expired work entry.
    :param state: The server's view of the child, or ``None`` when it is not
        listed or could not be read.
    :returns: True when the sweep should fail the entry itself.
    """
    if state is None or state.status is None:
        return True
    # A different dispatch's receipt, or none at all: recovery would skip it.
    return state.dispatch_id is None or state.dispatch_id != entry.work_id


def _launch_stall(
    entry: _SubagentWorkEntry, current: float, budget: float
) -> tuple[float, str, str] | None:
    """
    Describe an expired launch stall, or ``None`` when the entry is not stalled.

    :param entry: The work entry under examination.
    :param current: The sweep's clock reading, e.g. ``time.time()``.
    :param budget: The liveness budget in seconds, e.g. ``180.0``.
    :returns: ``(waited, stall, failure)`` once the budget is spent, else ``None``.
    """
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
        return None
    return None if waited < budget else (waited, stall, failure)


def expired_subagent_launches(
    *,
    now: float | None = None,
    timeout_s: float | None = None,
) -> list[_SubagentWorkEntry]:
    """
    Return the tracked dispatches whose liveness budget is spent.

    :param now: Clock override for tests, e.g. ``time.time()``.
    :param timeout_s: Budget override for tests; defaults to
        :func:`resolve_subagent_launch_timeout_s`.
    :returns: The expired entries, in tracking order.
    """
    budget = resolve_subagent_launch_timeout_s() if timeout_s is None else timeout_s
    if budget <= 0:
        return []
    current = time.time() if now is None else now
    return [
        entry
        for entry in list(_subagent_work_by_child.values())
        if _launch_stall(entry, current, budget) is not None
    ]


def reap_stalled_subagent_launches(
    *,
    now: float | None = None,
    timeout_s: float | None = None,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    child_states: Mapping[str, _ChildDispatchState] | None = None,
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
    :param child_states: The server's view of the expired dispatches, keyed by
        child session id, as :data:`ChildDispatchStatesReader` returns it. An
        expired dispatch the server still holds an undrained result for is
        handed to recovery as ``waiting`` rather than failed, so a lost start
        acknowledgment no longer fails a child that is in fact running. Omitted
        (or missing the child), the sweep judges from local timestamps alone.
    :returns: The entries that were failed by this sweep.
    """
    budget = resolve_subagent_launch_timeout_s() if timeout_s is None else timeout_s
    if budget <= 0:
        return []
    deliver = mark_subagent_work_terminal if mark_terminal is None else mark_terminal
    current = time.time() if now is None else now
    reaped: list[_SubagentWorkEntry] = []
    for entry in list(_subagent_work_by_child.values()):
        stalled = _launch_stall(entry, current, budget)
        if stalled is None:
            continue
        waited, stall, failure = stalled
        if child_states is not None and not _launch_timeout_is_judgeable(
            entry, child_states.get(entry.child_session_id)
        ):
            _logger.info(
                "Sub-agent dispatch %s for %.0fs but the server still holds its result; "
                "leaving it to recovery: parent=%s child=%s",
                stall,
                waited,
                entry.parent_session_id,
                entry.child_session_id,
            )
            # Recovery delivers a ``waiting`` dispatch's real outcome, and a late
            # start edge still promotes it to running.
            entry.status = "waiting"
            entry.child_start_reported = True
            entry.awaiting_child_start_since = None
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


async def _expired_child_states(
    child_states: ChildDispatchStatesReader | None,
    *,
    now: float | None = None,
    timeout_s: float | None = None,
) -> Mapping[str, _ChildDispatchState] | None:
    """
    Read the server's view of every expired dispatch, one call per parent.

    :param child_states: The reader, or ``None`` when the caller supplies none.
    :param now: Clock override for tests; pass the same reading the sweep gets,
        so both halves of one pass agree on which dispatches have expired.
    :param timeout_s: Budget override for tests, as for the sweep.
    :returns: Child states keyed by child session id, or ``None`` when there is
        no reader; a parent whose read fails contributes no entries, leaving its
        children to be judged locally.
    """
    if child_states is None:
        return None
    states: dict[str, _ChildDispatchState] = {}
    expired = expired_subagent_launches(now=now, timeout_s=timeout_s)
    for parent_id in {entry.parent_session_id for entry in expired}:
        try:
            states.update(await child_states(parent_id))
        except (_SubagentRecoveryReadError, httpx.HTTPError):
            # An unreadable parent falls back to the local verdict.
            _logger.warning(
                "Could not read sub-agent dispatch state for parent %s", parent_id, exc_info=True
            )
    return states


async def run_subagent_launch_reaper(
    *,
    interval_s: float = SUBAGENT_LAUNCH_REAP_INTERVAL_S,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    reconcile_pending: Callable[[], Awaitable[None]] | None = None,
    child_states: ChildDispatchStatesReader | None = None,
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
    :param child_states: Reader for the server's view of expired dispatches.
        Called once per parent that has one, so a sweep with nothing expired
        makes no server calls at all. A read failure leaves those children
        unknown, which judges them locally exactly as before.
    :returns: None.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            states = await _expired_child_states(child_states)
            reap_stalled_subagent_launches(mark_terminal=mark_terminal, child_states=states)
            # Reconcile after the sweep, not before: a dispatch the sweep just
            # handed over is ``waiting``, which is the only status recovery acts
            # on, so it is delivered in this same pass.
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
    if status_code == 409:
        try:
            if exc.response.json().get("error", {}).get("code") == ErrorCode.MANAGED_LAUNCH_FAILED:
                return False
        except (ValueError, AttributeError):
            pass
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
    POST a sub-agent wake notice; see :func:`_post_subagent_wake`.

    :returns: ``True`` unless every attempt failed; a wake recorded as not run
        counts as delivered, so it is never resent.
    """
    outcome = await _post_subagent_wake(
        server_client, parent_id, notice, created_by=created_by, stable_id=stable_id
    )
    return outcome is not WakeOutcome.FAILED


async def _post_subagent_wake(
    server_client: httpx.AsyncClient,
    parent_id: str,
    notice: str,
    *,
    created_by: str | None = None,
    stable_id: str | None = None,
    deadline: float | None = None,
    eligible: Callable[[], bool] | None = None,
    question_wake: ChildQuestionWake | None = None,
) -> WakeOutcome:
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
    :param deadline: A question's absolute expiry, bounding all sends and waits.
    :param eligible: Rechecked immediately before every HTTP attempt, including 429 resends.
    :returns: ``DELIVERED`` if a 2xx was confirmed, ``NOT_RUN`` if the server
        recorded the wake as a notice because its actor lost edit access, and
        ``FAILED`` if every attempt failed (transport error, timeout, or non-2xx
        response), or ``INELIGIBLE`` once a question expires or is disabled.
    """
    from omnigent.util.http_retry import wait_out_rate_limits

    stable_id = stable_id or uuid.uuid4().hex
    attribution_created_by = created_by
    timeout = asyncio.timeout(max(0.0, deadline - time.time()) if deadline is not None else None)
    try:
        async with timeout:
            for attempt in range(1, _WAKE_POST_MAX_ATTEMPTS + 1):
                try:
                    # A 429 comes before the server parks the POST at an ASK gate, so
                    # re-sending the same stable_id can't raise a second approval card.
                    send = functools.partial(
                        server_client.post,
                        f"/v1/sessions/{parent_id}/events",
                        json={
                            "type": "message",
                            **(
                                {"question_wake": question_wake.model_dump()}
                                if question_wake
                                else {}
                            ),
                            "data": {
                                "role": "user",
                                "stable_id": stable_id,
                                "content": [{"type": "input_text", "text": notice}],
                                **(
                                    {"origin": DEFERRED_WAKE_ORIGIN}
                                    if attribution_created_by is not None
                                    else {}
                                ),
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
                    )

                    async def send_if_eligible(
                        send: Callable[[], Awaitable[httpx.Response]] = send,
                    ) -> httpx.Response:
                        if (eligible is not None and not eligible()) or (
                            deadline is not None and time.time() >= deadline
                        ):
                            raise _WakeIneligible
                        return await send()

                    rate_limit_budget = _WAKE_POST_RATE_LIMIT_BUDGET_S
                    if deadline is not None:
                        rate_limit_budget = min(
                            rate_limit_budget, max(0.0, deadline - time.time())
                        )
                    resp = await wait_out_rate_limits(send_if_eligible, budget_s=rate_limit_budget)
                    if resp.status_code == 429:
                        # Still rate limited after the whole wait: the bounded retries
                        # below are for 5xx and transport failures, not to stack on it.
                        _logger.debug(
                            "Sub-agent wake POST for parent=%s still rate limited after %.0fs",
                            parent_id,
                            _WAKE_POST_RATE_LIMIT_BUDGET_S,
                            extra={"session_id": runner_primary_session_id()},
                        )
                        return WakeOutcome.FAILED
                    # Treat a non-2xx RESPONSE (e.g. a genuine 503 JSONResponse) as a
                    # failure — httpx does not raise on status by itself.
                    resp.raise_for_status()
                    if attribution_created_by is not None and wake_response_not_run(resp):
                        return WakeOutcome.NOT_RUN
                    return WakeOutcome.DELIVERED
                except (TimeoutError, httpx.HTTPError) as exc:
                    if (
                        question_wake is not None
                        and isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code == 409
                    ):
                        try:
                            error = exc.response.json().get("error")
                        except (ValueError, AttributeError):
                            error = None
                        if isinstance(error, dict) and error.get("question_wake_not_run") is True:
                            return WakeOutcome.INELIGIBLE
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
                    retryable = isinstance(exc, asyncio.TimeoutError) or _wake_post_is_retryable(
                        exc
                    )
                    _logger.debug(
                        "Sub-agent wake POST attempt %d/%d for parent=%s "
                        "failed (retryable=%s): %r",
                        attempt,
                        _WAKE_POST_MAX_ATTEMPTS,
                        parent_id,
                        retryable,
                        exc,
                        extra={"session_id": runner_primary_session_id()},
                    )
                    if last_attempt or not retryable:
                        return WakeOutcome.FAILED
                    delay_s = min(
                        _WAKE_POST_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
                        _WAKE_POST_RETRY_MAX_DELAY_S,
                    )
                    await _wake_retry_sleep(delay_s)
            return WakeOutcome.FAILED

    except _WakeIneligible:
        return WakeOutcome.INELIGIBLE
    except TimeoutError:
        if timeout.expired():
            return WakeOutcome.INELIGIBLE
        raise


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
    *, agent: str, title: str, status: str, pending: int | None
) -> str:
    """
    Build the framework notice that wakes a parent after a child finishes.

    :param agent: Sub-agent name from the parent spec, e.g. ``"researcher"``.
    :param title: Child instance title supplied at dispatch, e.g. ``"auth"``.
    :param status: Terminal child status, e.g. ``"completed"``, ``"failed"``,
        or ``"cancelled"``.
    :param pending: Undrained result count, or ``None`` for retry-stable notice text.
    :returns: A ``[System: ...]`` notice string, e.g. ``"[System: sub-agent
        researcher/auth finished (completed) — 1 result waiting in inbox. Call
        sys_read_inbox to collect.]"``.
    """
    noun = "result" if pending == 1 else "results"
    waiting = noun if pending is None else f"{pending} {noun}"
    return (
        f"[System: sub-agent {agent}/{title} finished ({status}) — "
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
    _ended_message_turns.pop(child_session_id, None)
    _refused_message_reports.pop(child_session_id, None)
    _taken_reports.pop(child_session_id, None)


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
