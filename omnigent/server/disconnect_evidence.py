"""Bounded tunnel-drop facts kept for delayed failure logging; no free text or identity."""

from __future__ import annotations

import datetime as dt
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
from omnigent.runner.transports.ws_tunnel.registry import RunnerSession

CloseCategory = Literal["idle_shutdown", "server_closed", "abnormal", "runner_closed", "none"]
# The code a socket reports when it dropped without any close frame.
_ABNORMAL_CLOSE_CODE = 1006
# Runners whose last drop stays recallable; the oldest is evicted first.
_RECENT_DROP_LIMIT = 4096


@dataclass(frozen=True)
class DisconnectEvidence:
    """What the server knew about one runner drop.

    :param disconnected_at: Unix epoch seconds when the tunnel's socket loop ended.
    :param close_code: The runner's close code, else the one this server
        requested, e.g. ``1006``; ``None`` if neither side sent one.
    :param close_reason_category: Who ended the tunnel and how; see
        :func:`DisconnectEvidence.from_session` for the precedence.
    :param connection_age_s: Seconds the tunnel stayed up before the drop.
    """

    disconnected_at: float
    close_code: int | None
    close_reason_category: CloseCategory
    connection_age_s: float

    @classmethod
    def from_session(cls, session: RunnerSession) -> DisconnectEvidence | None:
        """Read the drop from the tunnel's end snapshot, or ``None`` if it has none.

        A runner idle shutdown wins, then a close this server requested first,
        then a drop with no close frame (``1006``), then any other runner close.
        """
        end = session.ended
        if end is None:
            return None
        category: CloseCategory
        if end.peer_reason == RUNNER_IDLE_SHUTDOWN_CLOSE_REASON:
            category = "idle_shutdown"
        elif end.server_code is not None:
            category = "server_closed"
        elif end.peer_code == _ABNORMAL_CLOSE_CODE:
            category = "abnormal"
        elif end.peer_code is not None:
            category = "runner_closed"
        else:
            category = "none"
        return cls(
            disconnected_at=end.at,
            close_code=end.peer_code if end.peer_code is not None else end.server_code,
            close_reason_category=category,
            connection_age_s=round(max(0.0, end.at - session.connected_at), 3),
        )

    def log_attributes(self, *, hold_s: float | None, hold_outcome: str | None) -> dict[str, str]:
        """Flatten for a structured log row; string values only."""
        disconnected = dt.datetime.fromtimestamp(self.disconnected_at, dt.UTC)
        return {
            "drop_disconnected_at": disconnected.isoformat(timespec="milliseconds"),
            "drop_close_code": "unknown" if self.close_code is None else str(self.close_code),
            "drop_close_reason_category": self.close_reason_category,
            "drop_connection_age_s": str(self.connection_age_s),
            "hold_s": "none" if hold_s is None else str(round(hold_s, 3)),
            "hold_outcome": hold_outcome or "none",
        }


def drop_attributes(
    evidence: DisconnectEvidence | None,
    *,
    hold_s: float | None,
    hold_outcome: str | None,
) -> Mapping[str, str]:
    """Return the log attributes, or nothing when the drop was not captured."""
    if evidence is None:
        return {}
    return evidence.log_attributes(hold_s=hold_s, hold_outcome=hold_outcome)


def drop_fields(evidence: DisconnectEvidence | None) -> Mapping[str, str]:
    """Return only the ``drop_*`` attributes, for a failure decided without a host hold."""
    attributes = drop_attributes(evidence, hold_s=None, hold_outcome=None)
    return {key: value for key, value in attributes.items() if key.startswith("drop_")}


# Each runner's latest drop, and whether the runner continued on another replica since.
_recent_drops: OrderedDict[str, tuple[DisconnectEvidence, bool]] = OrderedDict()
# Each runner's newest connect time, so a reconnect only names its predecessor's drop.
_last_connections: OrderedDict[str, float] = OrderedDict()
_recent_drops_lock = threading.Lock()


def remember_runner_drop(
    runner_id: str, evidence: DisconnectEvidence | None, *, handed_off: bool = False
) -> None:
    """Keep *runner_id*'s latest tunnel drop for failures decided after the tunnel is gone.

    A *handed_off* runner continues on another replica (see
    :func:`note_runner_continued_elsewhere`).
    """
    with _recent_drops_lock:
        if evidence is not None:
            _recent_drops[runner_id] = (evidence, False)
            _recent_drops.move_to_end(runner_id)
            while len(_recent_drops) > _RECENT_DROP_LIMIT:
                _recent_drops.popitem(last=False)
    if handed_off:
        note_runner_continued_elsewhere(runner_id)


def note_runner_continued_elsewhere(runner_id: str | None) -> None:
    """Record that *runner_id* ran on another replica after its last drop here.

    This replica's history then no longer says what preceded a later return, so a
    reconnect names no drop; this replica's own relay still reads it.
    """
    if runner_id is None:
        return
    with _recent_drops_lock:
        _last_connections.pop(runner_id, None)
        entry = _recent_drops.get(runner_id)
        if entry is not None:
            _recent_drops[runner_id] = (entry[0], True)


def record_runner_connection(runner_id: str, connected_at: float) -> float | None:
    """Store *runner_id*'s newest connect time and return the previous one, if known."""
    with _recent_drops_lock:
        previous = _last_connections.get(runner_id)
        _last_connections[runner_id] = connected_at
        _last_connections.move_to_end(runner_id)
        while len(_last_connections) > _RECENT_DROP_LIMIT:
            _last_connections.popitem(last=False)
    return previous


def recent_runner_drop(
    runner_id: str | None, *, since: float, include_handoffs: bool = True
) -> DisconnectEvidence | None:
    """Return *runner_id*'s latest drop at or after *since* (Unix epoch seconds), else ``None``.

    With ``include_handoffs=False``, a drop the runner continued elsewhere after is skipped.
    """
    if runner_id is None:
        return None
    with _recent_drops_lock:
        entry = _recent_drops.get(runner_id)
    if entry is None:
        return None
    evidence, handed_off = entry
    if evidence.disconnected_at < since or (handed_off and not include_handoffs):
        return None
    return evidence


def reset_for_tests() -> None:
    """Forget every remembered drop and connection (test isolation)."""
    with _recent_drops_lock:
        _recent_drops.clear()
        _last_connections.clear()
