"""Server side of the host desktop viewer: tickets, admission limits and the splice.

A browser attach mints a single-use ticket bound to one host connection and
sends it to the host in ``host.desktop_open``. The host's data socket presents
the ticket, and the server splices the two sockets byte for byte. See
``designs/DESKTOP_VIEWER.md``.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

TICKET_TTL_S: Final = 30.0
RECHECK_INTERVAL_S: Final = 5.0

WS_CLOSE_DESKTOP_FORBIDDEN: Final = 4403
WS_CLOSE_DESKTOP_NOT_FOUND: Final = 4404
WS_CLOSE_DESKTOP_RETRY: Final = 4408
WS_CLOSE_DESKTOP_FELL_BEHIND: Final = 4413
WS_CLOSE_DESKTOP_BUSY: Final = 4429
WS_CLOSE_DESKTOP_UNSUPPORTED: Final = 4501
WS_CLOSE_DESKTOP_VNC_UNREACHABLE: Final = 4502
WS_CLOSE_DESKTOP_HOST_OFFLINE: Final = 4503


@dataclass(eq=False)
class PendingDesktopAttach:
    """One browser attach waiting for, then joined to, its host data socket.

    :param connection: The host connection the ticket was minted for.
    :param owner: Identity the data socket must authenticate as.
    """

    attach_id: str
    host_id: str
    connection: object
    owner: str | None
    expires_at: float
    data_socket: Any = None
    data_ready: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    abandoned: bool = False
    live: bool = False

    def deliver(self, socket: Any) -> bool:
        """Hand the accepted data socket to the waiting attach; ``False`` once it gave up."""
        if self.abandoned or self.data_socket is not None:
            return False
        self.data_socket = socket
        self.data_ready.set()
        return True


class DesktopTicketStore:
    """Per-replica tickets plus pending and live counts per host."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, PendingDesktopAttach] = {}
        self._pending: dict[str, set[PendingDesktopAttach]] = {}
        self._live: dict[str, set[PendingDesktopAttach]] = {}

    def _prune(self) -> None:
        now = self._clock()
        for ticket, pending in list(self._tickets.items()):
            if pending.expires_at <= now:
                del self._tickets[ticket]
                self._drop_pending(pending)

    def _drop_pending(self, pending: PendingDesktopAttach) -> None:
        waiting = self._pending.get(pending.host_id)
        if waiting is not None:
            waiting.discard(pending)
            if not waiting:
                del self._pending[pending.host_id]

    def pending_count(self, host_id: str) -> int:
        """Attaches for *host_id* still waiting for their data socket."""
        with self._lock:
            self._prune()
            return len(self._pending.get(host_id, ()))

    def admit(self, host_id: str, *, max_pending: int, max_live: int) -> bool:
        """Whether *host_id* has room for one more attach."""
        with self._lock:
            self._prune()
            return (
                len(self._pending.get(host_id, ())) < max_pending
                and len(self._live.get(host_id, ())) < max_live
            )

    def mint(
        self, *, host_id: str, connection: object, owner: str | None
    ) -> tuple[str, PendingDesktopAttach]:
        """Mint a ticket for a new pending attach on *connection*."""
        ticket = secrets.token_urlsafe(32)
        pending = PendingDesktopAttach(
            attach_id=uuid.uuid4().hex,
            host_id=host_id,
            connection=connection,
            owner=owner,
            expires_at=self._clock() + TICKET_TTL_S,
        )
        with self._lock:
            self._prune()
            self._tickets[ticket] = pending
            self._pending.setdefault(host_id, set()).add(pending)
        return ticket, pending

    def consume(
        self, ticket: str, *, host_id: str, connection: object | None, owner: str | None
    ) -> PendingDesktopAttach | None:
        """Take a ticket presented by a data socket, or ``None`` if it doesn't match."""
        with self._lock:
            self._prune()
            pending = self._tickets.get(ticket)
            if (
                pending is None
                or pending.host_id != host_id
                or pending.connection is not connection
                or pending.owner != owner
            ):
                return None
            del self._tickets[ticket]
            return pending

    def abandon(self, pending: PendingDesktopAttach) -> None:
        """Give up on *pending*: its ticket no longer works and its slot frees."""
        with self._lock:
            pending.abandoned = True
            for ticket, held in list(self._tickets.items()):
                if held is pending:
                    del self._tickets[ticket]
            self._drop_pending(pending)

    def go_live(self, pending: PendingDesktopAttach, *, max_live: int) -> bool:
        """Move *pending* from waiting to streaming, if the host has a viewer slot."""
        with self._lock:
            self._drop_pending(pending)
            live = self._live.setdefault(pending.host_id, set())
            if len(live) >= max_live:
                if not live:
                    del self._live[pending.host_id]
                return False
            live.add(pending)
            pending.live = True
            return True

    def end_live(self, pending: PendingDesktopAttach) -> None:
        """Release *pending*'s viewer slot."""
        with self._lock:
            live = self._live.get(pending.host_id)
            if live is not None:
                live.discard(pending)
                if not live:
                    del self._live[pending.host_id]
            pending.live = False
