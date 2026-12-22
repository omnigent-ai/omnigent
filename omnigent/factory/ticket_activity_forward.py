"""Forward local ticket activity hints to the peer that holds a project's board sockets."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.planes.api import (
    MAX_TICKET_ACTIVITY_IDS,
    TicketActivityPeer,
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
_GATE_NAME = "factory_ticket_activity_forward"


@dataclass
class _Pending:
    """One project's coalesced hints: its ticket ids, or ``None`` for every ticket."""

    ticket_ids: set[str] | None
    hints: int = 0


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
    A failed send loses hints but never the write that produced them.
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
        self._unsupported_until = 0.0
        self.lost = 0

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
            if self._clock() < self._unsupported_until or (
                key not in self._pending and len(self._pending) >= QUEUE_MAX
            ):
                self.lost += 1
                return
            pending = self._pending.setdefault(key, _Pending(set()))
            pending.hints += 1
            pending.ticket_ids = _coalesced(pending.ticket_ids, hint.ticket_ids)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._drain, name="ticket-activity-forward", daemon=True
                )
                self._thread.start()

    def _drain(self) -> None:
        while True:
            time.sleep(FLUSH_SECONDS)
            with self._lock:
                batches, self._pending = self._pending, {}
                if not batches:
                    self._thread = None
                    return
            for (workspace_id, project_id), pending in batches.items():
                self._send(workspace_id, project_id, pending)

    def _send(self, workspace_id: int, project_id: str, pending: _Pending) -> None:
        with self._lock:
            unsupported = self._clock() < self._unsupported_until
        if unsupported or not deployment_gate_enabled(self._enabled, _GATE_NAME):
            self._count_lost(pending.hints)
            return
        request = TicketActivityRequest(
            workspace_id=workspace_id,
            ticket_ids=None if pending.ticket_ids is None else sorted(pending.ticket_ids),
        )
        try:
            self._peer.send(project_id, request)
        except TicketActivityUnsupported:
            with self._lock:
                self._unsupported_until = self._clock() + UNSUPPORTED_SECONDS
            self._count_lost(pending.hints)
            _logger.warning("Ticket activity peer has no route; pausing sends for 300 seconds")
        except Exception:
            self._count_lost(pending.hints)
            _logger.warning("A ticket activity hint was lost", exc_info=True)

    def _count_lost(self, hints: int) -> None:
        with self._lock:
            self.lost += hints
