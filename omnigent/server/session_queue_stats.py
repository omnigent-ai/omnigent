"""In-process counters behind each session's ``queue_stats``.

Everything here lives on the replica that holds the session's runner tunnel and
is reset by a restart: turn time over the last 10 minutes, time the session spent
running with input waiting, and per-class counts of inputs that arrived, were
taken, merged, dropped or refused over the last 15 minutes. Nothing here reads
the database; queued counts come from the caller, which already lists the queue.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.db.workspace_cache import WorkspaceScopedCache

InputClass = Literal["person", "peer", "automatic", "timer"]
INPUT_CLASSES: tuple[InputClass, ...] = ("person", "peer", "automatic", "timer")
Outcome = Literal["arrived", "taken", "merged", "dropped", "refused"]
UtilizationState = Literal["idle", "ok", "busy", "over"]

UTILIZATION_WINDOW_S = 600.0
COUNTER_WINDOW_S = 900.0
# A session at or above this share of the window in turns is busy: 7.5 of 10 minutes.
BUSY_SHARE = 0.75
# Messages waited the whole window without a break while the session worked: it is falling behind.
OVER_QUEUED_S = UTILIZATION_WINDOW_S

_BUSY_STATUSES = frozenset({"running", "waiting"})


@dataclass
class _Intervals:
    """Closed ``(start, end)`` spans plus the one still open, pruned to a window."""

    open_since: float | None = None
    closed: deque[tuple[float, float]] = field(default_factory=deque)

    def set(self, active: bool, now: float) -> None:
        if active and self.open_since is None:
            self.open_since = now
        elif not active and self.open_since is not None:
            self.closed.append((self.open_since, now))
            self.open_since = None
        self.prune(now - COUNTER_WINDOW_S)

    def prune(self, before: float) -> None:
        while self.closed and self.closed[0][1] < before:
            self.closed.popleft()

    def spans(self, now: float) -> list[tuple[float, float]]:
        spans = list(self.closed)
        if self.open_since is not None:
            spans.append((self.open_since, now))
        return spans


@dataclass
class _SessionStats:
    busy: _Intervals = field(default_factory=_Intervals)
    waiting_input: _Intervals = field(default_factory=_Intervals)
    depth: dict[str, int] = field(default_factory=dict)
    events: dict[tuple[InputClass, Outcome], deque[float]] = field(default_factory=dict)


_lock = threading.Lock()
_sessions: WorkspaceScopedCache[str, _SessionStats] = WorkspaceScopedCache()
# When each workspace's quiet sessions were last swept.
_last_sweep: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()


def _quiet(stats: _SessionStats, before: float) -> bool:
    for spans in (stats.busy, stats.waiting_input):
        spans.prune(before)
        if spans.open_since is not None or spans.closed:
            return False
    return all(not times or times[-1] < before for times in stats.events.values())


def _stats(session_id: str, now: float) -> _SessionStats:
    if now - _last_sweep.get("", 0.0) >= 60.0:
        # Sessions with nothing in the last 15 minutes carry no information.
        _last_sweep[""] = now
        before = now - COUNTER_WINDOW_S
        for quiet in [key for key, value in _sessions.items() if _quiet(value, before)]:
            _sessions.pop(quiet, None)
    stats = _sessions.get(session_id)
    if stats is None:
        stats = _sessions[session_id] = _SessionStats()
    return stats


# Messages a non-native runner is holding for its next turn: (sender, from a peer).
_buffered: WorkspaceScopedCache[str, list[tuple[str, bool]]] = WorkspaceScopedCache()
# Scheduled tasks whose prompt went to the busy session and still waits, each marked
# with whether the session is native: a native one has read it once its transcript shows
# new input, a non-native one once its next turn starts.
_timers_waiting: WorkspaceScopedCache[str, dict[str, bool]] = WorkspaceScopedCache()


def record_status(session_id: str, status: str, *, now: float | None = None) -> None:
    """Note a turn-status transition: ``running`` and ``waiting`` count as busy."""
    at = time.time() if now is None else now
    with _lock:
        _stats(session_id, at).busy.set(status in _BUSY_STATUSES, at)
        if status not in _BUSY_STATUSES:
            # A non-native runner hands everything it buffered to the turn that follows.
            _buffered.pop(session_id, None)
            _timers_waiting.pop(session_id, None)


def turn_started(session_id: str) -> None:
    """A new turn began: it took everything the runner buffered and every prompt waiting.

    A non-native runner chains turns without an idle edge between them while its
    buffer holds messages, so the turn start, not the idle edge, settles them.
    """
    with _lock:
        _buffered.pop(session_id, None)
        _forget_timers_locked(session_id, native=False)


def input_taken(session_id: str) -> None:
    """A native session's transcript shows it read new input: its waiting prompts are taken.

    Native runners start a new turn as soon as a prompt reaches the terminal, before the
    agent reads it, so the turn start can't tell.
    """
    with _lock:
        _forget_timers_locked(session_id, native=True)


def _forget_timers_locked(session_id: str, *, native: bool) -> None:
    waiting = _timers_waiting.get(session_id)
    if waiting is None:
        return
    for task_id in [task for task, is_native in waiting.items() if is_native == native]:
        del waiting[task_id]
    if not waiting:
        _timers_waiting.pop(session_id, None)


def note_timer_sent(session_id: str, task_id: str, *, native: bool) -> None:
    """Note a scheduled task's prompt sent to the session; it waits if the session is busy."""
    with _lock:
        stats = _sessions.get(session_id)
        if stats is not None and stats.busy.open_since is not None:
            _timers_waiting.setdefault(session_id, {})[task_id] = native


def timer_waiting(session_id: str, task_id: str) -> bool:
    """Whether the task's last prompt to the session hasn't been taken by the agent yet."""
    with _lock:
        return task_id in _timers_waiting.get(session_id, {})


def note_buffered(session_id: str, sender: str, *, from_peer: bool) -> None:
    """Note a message the runner buffered for the session's next turn."""
    with _lock:
        _buffered.setdefault(session_id, []).append((sender, from_peer))


def buffered(session_id: str) -> list[tuple[str, bool]]:
    """The messages the runner holds for the session's next turn: (sender, from a peer)."""
    with _lock:
        return list(_buffered.get(session_id, ()))


def record_queue_depth(
    session_id: str,
    queued: int,
    *,
    source: Literal["saved", "pending"] = "saved",
    now: float | None = None,
) -> None:
    """Note how many inputs wait in one of the session's queues after a change to it."""
    at = time.time() if now is None else now
    with _lock:
        stats = _stats(session_id, at)
        stats.depth[source] = queued
        stats.waiting_input.set(any(stats.depth.values()), at)


def queue_depth(session_id: str) -> int:
    """The depths the session's queues last reported, added: an upper bound on what waits."""
    with _lock:
        stats = _sessions.get(session_id)
        return sum(stats.depth.values()) if stats is not None else 0


def install() -> None:
    """Have the pending index report its depth and drops, as the saved queue does."""
    from omnigent.runtime import pending_inputs

    pending_inputs.set_depth_listener(
        lambda session_id, queued: record_queue_depth(session_id, queued, source="pending")
    )
    pending_inputs.set_drop_listener(
        lambda session_id, from_peer, _reason: record(
            session_id, "peer" if from_peer else "person", "dropped"
        )
    )


def input_class(automatic: str | None) -> InputClass:
    """The class of a saved input from its automatic kind (``None`` for a person's)."""
    if automatic is None:
        return "person"
    return "timer" if automatic == "scheduled_prompt" else "automatic"


def record(
    session_id: str, input_class: InputClass, outcome: Outcome, *, now: float | None = None
) -> None:
    """Count one input of ``input_class`` that arrived, was taken, merged, dropped or refused."""
    at = time.time() if now is None else now
    with _lock:
        times = _stats(session_id, at).events.setdefault((input_class, outcome), deque())
        times.append(at)
        while times and times[0] < at - COUNTER_WINDOW_S:
            times.popleft()


def forget(session_id: str) -> None:
    """Drop a deleted session's counters."""
    with _lock:
        _sessions.pop(session_id, None)
        _buffered.pop(session_id, None)
        _timers_waiting.pop(session_id, None)


def _overlap(spans: list[tuple[float, float]], start: float, end: float) -> float:
    return sum(max(0.0, min(b, end) - max(a, start)) for a, b in spans)


def _both(
    first: list[tuple[float, float]], second: list[tuple[float, float]], start: float, end: float
) -> float:
    total = 0.0
    for a, b in first:
        for c, d in second:
            total += max(0.0, min(b, d, end) - max(a, c, start))
    return total


def utilization(session_id: str, *, now: float | None = None) -> dict[str, Any] | None:
    """
    Turn time over the last 10 minutes, or ``None`` when this replica has no record.

    :returns: ``{"busy_5m_s", "queued_while_busy_5m_s", "queued_for_s",
        "utilization_state"}``, where the first two cover the whole window despite
        their names, kept for older clients; ``queued_for_s`` is how long messages have
        waited without a break, up to now (``0`` when none wait), and the state is
        ``idle`` (no turn time and nothing waiting), ``ok`` (busy under 75% of the
        window), ``busy`` (75% or more) or ``over`` (working now, with messages
        waiting for 10 minutes or more without a break).
    """
    at = time.time() if now is None else now
    start = at - UTILIZATION_WINDOW_S
    with _lock:
        stats = _sessions.get(session_id)
        if stats is None:
            return None
        busy = stats.busy.spans(at)
        waiting = stats.waiting_input.spans(at)
        working = stats.busy.open_since is not None
        queued_since = stats.waiting_input.open_since
    busy_s = _overlap(busy, start, at)
    queued_while_busy_s = _both(busy, waiting, start, at)
    queued_for_s = 0.0 if queued_since is None else max(0.0, at - queued_since)
    state: UtilizationState
    if working and queued_for_s >= OVER_QUEUED_S:
        state = "over"
    elif busy_s >= BUSY_SHARE * UTILIZATION_WINDOW_S:
        state = "busy"
    elif busy_s > 0 or _overlap(waiting, start, at) > 0:
        state = "ok"
    else:
        state = "idle"
    return {
        "busy_5m_s": round(busy_s, 1),
        "queued_while_busy_5m_s": round(queued_while_busy_s, 1),
        "queued_for_s": round(queued_for_s, 1),
        "utilization_state": state,
    }


def utilization_state(session_id: str, *, now: float | None = None) -> UtilizationState | None:
    """The session's ``utilization_state``, or ``None`` when this replica has no record."""
    result = utilization(session_id, now=now)
    return None if result is None else result["utilization_state"]


def counts(session_id: str, *, now: float | None = None) -> dict[InputClass, dict[str, int]]:
    """Per class, how many inputs arrived, were taken, merged, dropped or refused in 15 min."""
    at = time.time() if now is None else now
    with _lock:
        stats = _sessions.get(session_id)
        events = dict(stats.events) if stats is not None else {}
        return {
            input_class: {
                f"{outcome}_15m": sum(
                    1
                    for moment in events.get((input_class, outcome), ())
                    if moment >= at - COUNTER_WINDOW_S
                )
                for outcome in ("arrived", "taken", "merged", "dropped", "refused")
            }
            for input_class in INPUT_CLASSES
        }
