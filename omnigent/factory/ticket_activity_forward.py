"""Forward local ticket activity hints to the peer that holds a project's board sockets."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnigent.planes.api import (
    MAX_TICKET_ACTIVITY_IDS,
    TicketActivityPeer,
    TicketActivityProjectUnavailable,
    TicketActivityRequest,
    TicketActivityUnsupported,
)
from omnigent.server.feature_flags import DeploymentGate, deployment_gate_enabled

if TYPE_CHECKING:
    from omnigent.factory.runtime import TicketActivityHint

_logger = logging.getLogger(__name__)
QUEUE_MAX = 1_000
FLUSH_SECONDS = 1.0
UNSUPPORTED_SECONDS = 300.0
FAILURE_BACKOFF_SECONDS = 30.0
FAILURE_BACKOFF_MAX_SECONDS = 300.0
CLOSE_JOIN_SECONDS = 2.0
_GATE_NAME = "factory_ticket_activity_forward"


@dataclass
class _Pending:
    """One project's coalesced hints: its ticket ids, or ``None`` for every ticket."""

    ticket_ids: set[str] | None
    ticket_stages: dict[str, str | None] = field(default_factory=dict)
    # Tickets whose stage is unknown or conflicting in this batch; they're sent without one.
    conflicted_ticket_ids: set[str] = field(default_factory=set)


def _coalesced(current: set[str] | None, incoming: frozenset[str] | None) -> set[str] | None:
    """The union of two hint sets; ``None`` (every ticket) if either is, or if it grows too big."""
    if current is None or incoming is None:
        return None
    merged = current | incoming
    return merged if len(merged) <= MAX_TICKET_ACTIVITY_IDS else None


class TicketActivityForwarder:
    """Send local hints to a peer, one coalesced batch per project each second.

    :meth:`offer` runs on writer threads and only queues. A daemon thread sends while the
    queue has work and exits once it empties, so an idle or disabled forwarder runs nothing.
    A failed send drops its hints and pauses sends; it never fails the write that made them.
    A 409 drops only its project's hints. :meth:`close` stops the thread and drops the queue.
    """

    def __init__(
        self,
        peer: TicketActivityPeer,
        *,
        enabled: DeploymentGate,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._peer = peer
        self._enabled = enabled
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[tuple[int, str], _Pending] = {}
        self._thread: threading.Thread | None = None
        self._pause_until = 0.0
        self._failures = 0
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        """Whether a send thread is alive; one runs only while hints are queued."""
        with self._lock:
            return self._thread is not None

    def offer(self, hint: TicketActivityHint) -> None:
        """Queue a local hint. The gate is read first, so while it is off nothing is queued."""
        if hint.remote or not deployment_gate_enabled(self._enabled, _GATE_NAME):
            return
        key = (hint.workspace_id, hint.project_id)
        with self._lock:
            if (
                self._stop.is_set()
                or self._clock() < self._pause_until
                or (key not in self._pending and len(self._pending) >= QUEUE_MAX)
            ):
                return
            pending = self._pending.setdefault(key, _Pending(set()))
            pending.ticket_ids = _coalesced(pending.ticket_ids, hint.ticket_ids)
            if pending.ticket_ids is None:
                pending.ticket_stages.clear()
                pending.conflicted_ticket_ids.clear()
            else:
                for ticket_id in hint.ticket_ids or ():
                    if ticket_id in pending.conflicted_ticket_ids:
                        continue
                    if hint.ticket_stages is not None and ticket_id in hint.ticket_stages:
                        stage = hint.ticket_stages[ticket_id]
                        if (
                            ticket_id in pending.ticket_stages
                            and pending.ticket_stages[ticket_id] != stage
                        ):
                            pending.conflicted_ticket_ids.add(ticket_id)
                            pending.ticket_stages.pop(ticket_id)
                        else:
                            pending.ticket_stages[ticket_id] = stage
                    else:
                        pending.conflicted_ticket_ids.add(ticket_id)
                        pending.ticket_stages.pop(ticket_id, None)
            if self._thread is None:
                self._start_thread()

    def _start_thread(self) -> None:
        """Start the send thread under the lock; if the start fails, the next offer retries."""
        thread = threading.Thread(target=self._drain, name="ticket-activity-forward", daemon=True)
        try:
            thread.start()
        except RuntimeError as error:
            _logger.warning("Ticket activity forwarding could not start a thread: %s", error)
            return
        self._thread = thread

    def close(self) -> None:
        """Stop the send thread and drop queued hints; waits briefly for an in-flight send."""
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._pending = {}
        # The thread clears ``_thread`` itself on exit, so ``running`` stays true until then.
        if thread is not None and thread is not threading.current_thread():
            thread.join(CLOSE_JOIN_SECONDS)
            if thread.is_alive():
                _logger.warning("Ticket activity forwarding did not stop within the join timeout")

    def _drain(self) -> None:
        try:
            while not self._stop.wait(FLUSH_SECONDS):
                with self._lock:
                    batches, self._pending = self._pending, {}
                    if not batches:
                        # Cleared under the lock, so an offer after this starts a new thread.
                        self._thread = None
                        return
                for (workspace_id, project_id), pending in batches.items():
                    self._send(workspace_id, project_id, pending)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _send(self, workspace_id: int, project_id: str, pending: _Pending) -> None:
        with self._lock:
            paused = self._clock() < self._pause_until
        if self._stop.is_set() or paused or not deployment_gate_enabled(self._enabled, _GATE_NAME):
            return
        try:
            request = TicketActivityRequest(
                workspace_id=workspace_id,
                ticket_ids=None if pending.ticket_ids is None else sorted(pending.ticket_ids),
                ticket_stages=pending.ticket_stages or None,
            )
            self._peer.send(project_id, request)
        except TicketActivityUnsupported:
            _logger.warning(
                "Ticket activity peer has no route; pausing sends for %.0f seconds",
                UNSUPPORTED_SECONDS,
            )
            self._pause(UNSUPPORTED_SECONDS)
        except TicketActivityProjectUnavailable:
            # Only this project's hints are dropped; the peer's other projects still send.
            _logger.debug("Ticket activity peer does not serve project %s", project_id)
        except Exception:
            if self._stop.is_set():
                # The peer is closed at shutdown, so a failed send then is expected.
                _logger.debug("Ticket activity send failed while the forwarder stopped")
                return
            # Each failure starts one pause, so this logs once per pause, not per send.
            with self._lock:
                self._failures += 1
                exponent = min(self._failures - 1, 4)
                seconds = min(FAILURE_BACKOFF_SECONDS * 2**exponent, FAILURE_BACKOFF_MAX_SECONDS)
            _logger.warning(
                "Ticket activity peer failed; pausing sends for %.0f seconds",
                seconds,
                exc_info=True,
            )
            self._pause(seconds)
        else:
            with self._lock:
                self._failures = 0

    def _pause(self, seconds: float) -> None:
        """Stop sending for *seconds*; hints offered meanwhile are dropped."""
        with self._lock:
            self._pause_until = self._clock() + seconds
